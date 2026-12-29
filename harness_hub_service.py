# -*- coding: utf-8 -*-
"""
多 Harness 中控台核心服务（Meta-Harness Hub · harness_hub_service.py）

架构要点：
  - 统一管理 4 个本机 Harness（严格按接入顺序）：
      ① antigravity（Tier 1 原生直连，已完成）
      ② workbuddy（阶段 2）
      ③ dsh（阶段 3）
      ④ workbuddy_ai（阶段 4）
  - 主协调 AI（@coordinator）默认绑定 Antigravity · Gemini Helium（模型氦），
    支持在需要时可选故障回落到全局 ai_service.py。
  - 统一项目/分组池：一次创建，自动映射到各 Harness（Antigravity -> projectId，CLI -> cwd）。
  - 原子写盘（harness_hub_state.json / harness_hub_config.json，均已加入 .gitignore）。
  - 跨 Harness Swarm 协作拓扑执行器：支持并行阶段、人工确认门禁（gate）与受控「↺ 打回修改」回环。
"""
import base64
import copy
import datetime
import inspect
import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

import ai_service
from harness_adapters.antigravity_adapter import AntigravityAdapter
from harness_adapters.base import BaseHarnessAdapter, extract_artifacts_from_message
from harness_adapters.dsh_adapter import DSHAdapter
from harness_adapters.doubaowork_adapter import DoubaoWorkAdapter
from harness_adapters.workbuddy_adapter import WorkBuddyAdapter
from harness_adapters.workbuddy_ai_adapter import WorkBuddyAIAdapter

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(ROOT, "harness_hub_state.json")
CONFIG_FILE = os.path.join(ROOT, "harness_hub_config.json")
ICONS_FILE = os.path.join(ROOT, "harness_adapters", "icons.json")
HUB_UPLOADS_DIR = os.path.join(ROOT, "hub_uploads")
HUB_UPLOAD_MAX_BYTES = 20 * 1024 * 1024

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}
_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".csv", ".tsv", ".log", ".xml", ".html", ".htm", ".css", ".js", ".mjs", ".ts",
    ".tsx", ".jsx", ".py", ".java", ".cs", ".cpp", ".c", ".h", ".go", ".rs", ".lua",
    ".sh", ".bat", ".ps1", ".sql", ".proto",
}

_LOCK = threading.RLock()

DEFAULT_CONFIG: Dict[str, Any] = {
    "masterAi": {
        "provider": "antigravity",
        "model": "Gemini Helium",
        "mode": "Medium",
        "fallbackToGlobalAi": True,
    },
    "antigravity": {
        "lsAddress": "",
        "csrfToken": "",
    },
    "dsh": {
        "customApiKey": "",
        "deepseekApiKey": "",
        "ourFreeModelApiKey": "",
    },
    "doubaowork": {
        "arkApiKey": "",
        "arkBaseUrl": "https://ark.cn-beijing.volces.com/api/v3",
        "arkModel": "",
    },
}

DEFAULT_STATE: Dict[str, Any] = {
    "v": 1,
    "projects": [],
    "tasks": [],
    "updatedAt": 0,
}

ADAPTER_ORDER = ["antigravity", "workbuddy", "dsh", "workbuddy_ai", "doubaowork"]


def _now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_hm() -> str:
    return datetime.datetime.now().strftime("%H:%M")


def _uid(prefix: str = "t") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _load_json(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return copy.deepcopy(default)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return copy.deepcopy(default)


def _save_json_atomic(path: str, obj: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_icons() -> Dict[str, str]:
    if not os.path.isfile(ICONS_FILE):
        return {}
    try:
        with open(ICONS_FILE, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _mask_key(val: str) -> str:
    s = str(val or "")
    if not s:
        return ""
    return (s[:4] + "****" + s[-4:]) if len(s) > 10 else "***"


def get_config(mask_secret: bool = True) -> Dict[str, Any]:
    with _LOCK:
        raw = _load_json(CONFIG_FILE, DEFAULT_CONFIG)
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        if isinstance(raw.get("masterAi"), dict):
            cfg["masterAi"].update(raw["masterAi"])
        if isinstance(raw.get("antigravity"), dict):
            cfg["antigravity"].update(raw["antigravity"])
        if isinstance(raw.get("dsh"), dict):
            cfg["dsh"].update(raw["dsh"])
        if isinstance(raw.get("doubaowork"), dict):
            cfg["doubaowork"].update(raw["doubaowork"])
        if mask_secret:
            tok = str(cfg["antigravity"].get("csrfToken") or "")
            cfg["antigravity"]["csrfTokenSet"] = bool(tok)
            cfg["antigravity"]["csrfTokenMasked"] = _mask_key(tok)
            cfg["antigravity"]["csrfToken"] = ""
            cfg["antigravity"]["envPresent"] = bool(
                os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
            )
            cfg["antigravity"]["envAddress"] = str(os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "")
            yk = str(cfg["dsh"].get("customApiKey") or "")
            dk = str(cfg["dsh"].get("deepseekApiKey") or "")
            ok_key = str(cfg["dsh"].get("ourFreeModelApiKey") or "")
            cfg["dsh"]["customApiKeySet"] = bool(yk)
            cfg["dsh"]["customApiKeyMasked"] = _mask_key(yk)
            cfg["dsh"]["customApiKey"] = ""
            cfg["dsh"]["deepseekApiKeySet"] = bool(dk)
            cfg["dsh"]["deepseekApiKeyMasked"] = _mask_key(dk)
            cfg["dsh"]["deepseekApiKey"] = ""
            cfg["dsh"]["ourFreeModelApiKeySet"] = bool(ok_key)
            cfg["dsh"]["ourFreeModelApiKeyMasked"] = _mask_key(ok_key)
            cfg["dsh"]["ourFreeModelApiKey"] = ""
            ak = str(cfg["doubaowork"].get("arkApiKey") or "")
            cfg["doubaowork"]["arkApiKeySet"] = bool(ak)
            cfg["doubaowork"]["arkApiKeyMasked"] = _mask_key(ak)
            cfg["doubaowork"]["arkApiKey"] = ""
            cfg["doubaowork"]["envPresent"] = bool(os.environ.get("ARK_API_KEY"))
        return cfg


def save_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    with _LOCK:
        cur = get_config(mask_secret=False)
        if isinstance(patch, dict):
            if isinstance(patch.get("masterAi"), dict):
                for k in ("provider", "model", "mode", "fallbackToGlobalAi"):
                    if k in patch["masterAi"]:
                        cur["masterAi"][k] = patch["masterAi"][k]
            if isinstance(patch.get("antigravity"), dict):
                ag = patch["antigravity"]
                if "lsAddress" in ag:
                    addr = str(ag.get("lsAddress") or "").strip()
                    addr = re.sub(r"^https?://", "", addr).rstrip("/")
                    cur["antigravity"]["lsAddress"] = addr
                if ag.get("clearToken"):
                    cur["antigravity"]["csrfToken"] = ""
                elif str(ag.get("csrfToken") or "").strip():
                    cur["antigravity"]["csrfToken"] = str(ag["csrfToken"]).strip()
            if isinstance(patch.get("dsh"), dict):
                dsh_p = patch["dsh"]
                if dsh_p.get("clearCustomKey"):
                    cur["dsh"]["customApiKey"] = ""
                elif str(dsh_p.get("customApiKey") or "").strip():
                    cur["dsh"]["customApiKey"] = str(dsh_p["customApiKey"]).strip()
                if dsh_p.get("clearDeepseekKey"):
                    cur["dsh"]["deepseekApiKey"] = ""
                elif str(dsh_p.get("deepseekApiKey") or "").strip():
                    cur["dsh"]["deepseekApiKey"] = str(dsh_p["deepseekApiKey"]).strip()
                if dsh_p.get("clearOurFreeModelKey"):
                    cur["dsh"]["ourFreeModelApiKey"] = ""
                elif str(dsh_p.get("ourFreeModelApiKey") or "").strip():
                    cur["dsh"]["ourFreeModelApiKey"] = str(dsh_p["ourFreeModelApiKey"]).strip()
            if isinstance(patch.get("doubaowork"), dict):
                dw_p = patch["doubaowork"]
                if "arkBaseUrl" in dw_p:
                    cur["doubaowork"]["arkBaseUrl"] = str(dw_p.get("arkBaseUrl") or "").strip() or "https://ark.cn-beijing.volces.com/api/v3"
                if "arkModel" in dw_p:
                    cur["doubaowork"]["arkModel"] = str(dw_p.get("arkModel") or "").strip()
                if dw_p.get("clearArkKey"):
                    cur["doubaowork"]["arkApiKey"] = ""
                elif str(dw_p.get("arkApiKey") or "").strip():
                    cur["doubaowork"]["arkApiKey"] = str(dw_p["arkApiKey"]).strip()
        _save_json_atomic(CONFIG_FILE, cur)
        return {"ok": True, "config": get_config(mask_secret=True)}


def _build_adapters() -> Dict[str, BaseHarnessAdapter]:
    cfg = get_config(mask_secret=False)
    icons = _load_icons()
    return {
        "antigravity": AntigravityAdapter(config=cfg.get("antigravity") or {}, icon_data_url=icons.get("antigravity") or ""),
        "workbuddy": WorkBuddyAdapter(icon_data_url=icons.get("workbuddy") or ""),
        "dsh": DSHAdapter(config=cfg.get("dsh") or {}, icon_data_url=icons.get("dsh") or ""),
        "workbuddy_ai": WorkBuddyAIAdapter(icon_data_url=icons.get("workbuddy_ai") or ""),
        "doubaowork": DoubaoWorkAdapter(config=cfg.get("doubaowork") or {}, icon_data_url=icons.get("doubaowork") or ""),
    }


def _load_state() -> Dict[str, Any]:
    st = _load_json(STATE_FILE, DEFAULT_STATE)
    st.setdefault("projects", [])
    st.setdefault("tasks", [])
    return st


def _save_state(st: Dict[str, Any]) -> None:
    st["updatedAt"] = int(time.time() * 1000)
    _save_json_atomic(STATE_FILE, st)


def _sync_projects_locked(st: Dict[str, Any], adapters: Dict[str, BaseHarnessAdapter]) -> bool:
    """自动从各已接入 Harness 导入并去重已有项目/工作区。"""
    projects: List[Dict[str, Any]] = st.setdefault("projects", [])
    changed = False
    by_ag_pid = {p.get("antigravityProjectId"): p for p in projects if p.get("antigravityProjectId")}
    by_path = {str(p.get("path") or "").lower().rstrip("\\/"): p for p in projects if p.get("path")}

    ag_projects = adapters["antigravity"].list_projects()
    for ap in ag_projects:
        apid = ap.get("antigravityProjectId") or ""
        norm_p = str(ap.get("path") or "").lower().rstrip("\\/")
        if apid and apid in by_ag_pid:
            continue
        if norm_p and norm_p in by_path:
            existing = by_path[norm_p]
            if not existing.get("antigravityProjectId") and apid:
                existing["antigravityProjectId"] = apid
                changed = True
            continue
        rec = {
            "id": _uid("p"),
            "name": ap.get("name") or f"项目 {apid[:8]}",
            "path": ap.get("path") or "",
            "antigravityProjectId": apid,
            "source": "antigravity",
            "createdAt": _now_iso(),
        }
        projects.append(rec)
        if apid:
            by_ag_pid[apid] = rec
        if norm_p:
            by_path[norm_p] = rec
        changed = True

    # 自动从 WorkBuddy / DSH / WorkBuddy AI 导入并去重已有工作区目录
    for hid in ("workbuddy", "dsh", "workbuddy_ai"):
        ad = adapters.get(hid)
        if not ad:
            continue
        try:
            for hp in ad.list_projects()[:12]:
                p_path = str(hp.get("path") or "").strip()
                if not p_path:
                    continue
                norm_p = p_path.lower().rstrip("\\/")
                if norm_p in by_path:
                    continue
                nm = str(hp.get("name") or os.path.basename(p_path.rstrip("\\/")) or hid).strip()[:60]
                rec = {
                    "id": _uid("p"),
                    "name": nm,
                    "path": p_path,
                    "antigravityProjectId": "",
                    "source": hid,
                    "createdAt": _now_iso(),
                }
                projects.append(rec)
                by_path[norm_p] = rec
                changed = True
        except Exception:
            pass

    if not projects:
        projects.append({
            "id": "p_default",
            "name": "默认临时分组",
            "path": "",
            "antigravityProjectId": "",
            "source": "hub",
            "createdAt": _now_iso(),
        })
        changed = True
    return changed


def save_project(name: str, path: str = "") -> Dict[str, Any]:
    nm = str(name or "").strip()
    if not nm:
        return {"ok": False, "error": "分组名称不能为空"}
    pt = str(path or "").strip()
    with _LOCK:
        st = _load_state()
        for p in st["projects"]:
            if p.get("name") == nm:
                return {"ok": False, "error": f"已存在同名分组「{nm}」"}
        proj = {
            "id": _uid("p"),
            "name": nm[:60],
            "path": pt[:260],
            "antigravityProjectId": "",
            "source": "hub",
            "createdAt": _now_iso(),
        }
        # 若本地路径匹配已有 Antigravity 项目，自动绑定 projectId
        adapters = _build_adapters()
        norm = pt.lower().rstrip("\\/")
        if norm:
            for ap in adapters["antigravity"].list_projects():
                ap_norm = str(ap.get("path") or "").lower().rstrip("\\/")
                if ap_norm and ap_norm == norm:
                    proj["antigravityProjectId"] = ap.get("antigravityProjectId") or ""
                    break
        st["projects"].append(proj)
        _save_state(st)
        return {"ok": True, "project": proj, "projects": st["projects"]}


def _find_project(st: Dict[str, Any], project_id: str) -> Dict[str, Any]:
    for p in st.get("projects") or []:
        if p.get("id") == project_id or p.get("antigravityProjectId") == project_id:
            return p
    return (st.get("projects") or [{}])[0] if st.get("projects") else {}


def _find_task(st: Dict[str, Any], task_id: str) -> Optional[Dict[str, Any]]:
    for t in st.get("tasks") or []:
        if t.get("id") == task_id:
            return t
    return None


def _count_active_by_harness(tasks: List[Dict[str, Any]]) -> Dict[str, int]:
    cnt = {hid: 0 for hid in ADAPTER_ORDER}
    for t in tasks:
        if t.get("archived"):
            continue
        if t.get("kind") == "collab":
            for m in t.get("members") or []:
                h = m.get("harness")
                if h in cnt:
                    cnt[h] += 1
        else:
            h = t.get("harness")
            if h in cnt:
                cnt[h] += 1
    return cnt


def get_config_panel_state() -> Dict[str, Any]:
    """轻量极速配置态（仅探测 Antigravity 与 DSH 本地转发状态），避免弹窗等待 4 端全量探测。"""
    raw_cfg = get_config(mask_secret=False)
    ag_probe = AntigravityAdapter(config=raw_cfg.get("antigravity") or {}).probe()
    dsh_forward = DSHAdapter(config=raw_cfg.get("dsh") or {})._read_our_free_model_forward(probe_http=True)
    masked_cfg = get_config(mask_secret=True)
    return {
        "ok": True,
        "config": masked_cfg,
        "antigravityConnected": bool(ag_probe.get("apiConnected")),
        "antigravityProbe": ag_probe,
        "dshForward": dsh_forward,
    }


def _normalize_stale_error_tasks_locked(st: Dict[str, Any]) -> bool:
    changed = False
    for t in st.get("tasks") or []:
        if t.get("archived") or t.get("kind") != "single":
            continue
        msgs = t.get("messages") or []
        last_m = msgs[-1] if msgs else None
        if not last_m or last_m.get("role") != "assistant":
            continue
        txt_l = str(last_m.get("text") or "").lower()
        is_auth_err = ("authentication required" in txt_l or "please use /login" in txt_l)
        if last_m.get("status") == "error" or is_auth_err:
            if t.get("status") != "error":
                t["status"] = "error"
                changed = True
            if is_auth_err and last_m.get("status") != "error":
                last_m["status"] = "error"
                last_m["text"] = (
                    "执行失败：当前选择的云端模型尚未在命令行登录（需在终端运行 codebuddy 后执行 /login），"
                    "请改选顶部标注「✓ 直连可用」的模型（如 custom-local:k3.1-pro）。"
                )
                changed = True
    return changed


def get_overview() -> Dict[str, Any]:
    adapters = _build_adapters()
    # 先在锁外完成耗时较长的 4 端探测，再加锁读取最新任务快照，避免并发归档/新建被旧快照覆盖
    raw_descs = {hid: adapters[hid].to_descriptor() for hid in ADAPTER_ORDER}
    with _LOCK:
        st = _load_state()
        dirty = _sync_projects_locked(st, adapters)
        if _normalize_stale_error_tasks_locked(st):
            dirty = True
        if dirty:
            _save_state(st)
        tasks = list(st.get("tasks") or [])
        projects = list(st.get("projects") or [])

    active_counts = _count_active_by_harness(tasks)
    harnesses = []
    for hid in ADAPTER_ORDER:
        desc = dict(raw_descs[hid])
        desc["activeTaskCount"] = active_counts.get(hid, 0)
        harnesses.append(desc)

    cfg = get_config(mask_secret=True)
    ag_desc = next((h for h in harnesses if h["id"] == "antigravity"), {})
    running_n = sum(1 for t in tasks if not t.get("archived") and t.get("status") in ("running", "waiting_gate"))
    archived_n = sum(1 for t in tasks if t.get("archived"))
    online_n = sum(1 for h in harnesses if h.get("online"))

    return {
        "ok": True,
        "harnesses": harnesses,
        "projects": projects,
        "tasks": tasks,
        "masterAi": cfg["masterAi"],
        "antigravityConnected": bool(ag_desc.get("apiConnected")),
        "antigravityConfig": cfg["antigravity"],
        "dshConfig": cfg["dsh"],
        "doubaoworkConfig": cfg["doubaowork"],
        "stats": {
            "total": len(tasks),
            "running": running_n,
            "archived": archived_n,
            "onlineHarnesses": online_n,
            "totalHarnesses": len(harnesses),
        },
    }


def wake_harness(harness_id: str, session_id: str = "") -> Dict[str, Any]:
    adapters = _build_adapters()
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}
    return ad.wake_app(session_id=session_id or None)


def launch_cli_login(harness_id: str) -> Dict[str, Any]:
    adapters = _build_adapters()
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}
    return ad.launch_cli_login()


def get_cli_login_status(harness_id: str) -> Dict[str, Any]:
    adapters = _build_adapters()
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}
    return ad.get_cli_login_status()


def cancel_cli_login(harness_id: str) -> Dict[str, Any]:
    adapters = _build_adapters()
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}
    return ad.cancel_cli_login()


def _refresh_single_task_locked(task: Dict[str, Any], adapters: Dict[str, BaseHarnessAdapter]) -> bool:
    if task.get("kind") != "single":
        return False
    hid = task.get("harness") or ""
    sid = task.get("sessionId") or ""
    ad = adapters.get(hid)
    if not ad or not sid:
        return False
    polled = ad.poll_status(sid)
    if not polled.get("ok"):
        return False

    run_state = polled.get("runState") or "RUN_STATE_IDLE"
    live_msgs = polled.get("messages") or []
    last_polled_status = str((live_msgs[-1].get("status") if live_msgs else "") or "")
    new_status = "running" if "RUNNING" in run_state else "completed"
    changed = False

    if last_polled_status == "error":
        new_status = "error"
        err_txt = str(live_msgs[-1].get("text") or "")[:300]
        if task.get("lastError") != err_txt:
            task["lastError"] = err_txt
            changed = True
    elif new_status == "completed" and task.get("lastError"):
        task["lastError"] = ""
        changed = True

    if polled.get("sessionId") and polled["sessionId"] != task.get("sessionId"):
        task["sessionId"] = polled["sessionId"]
        changed = True
    if task.get("status") != new_status and not task.get("archived"):
        task["status"] = new_status
        changed = True
    if polled.get("updatedAt") and polled["updatedAt"] != task.get("nativeUpdatedAt"):
        task["nativeUpdatedAt"] = polled["updatedAt"]
        changed = True

    if live_msgs:
        # 保留中台主 AI 路由决策卡片、附件信息、以及尚未落盘的本地 pending user 消息
        old_msgs = task.get("messages") or []
        router_cards = [m for m in old_msgs if m.get("role") == "router"]
        old_att_users = [m for m in old_msgs if m.get("role") == "user" and m.get("attachments")]
        old_pending_users = [m for m in old_msgs if m.get("role") == "user" and m.get("localPending")]
        live_copy = copy.deepcopy(live_msgs)
        if old_att_users:
            used = set()
            for om in old_att_users:
                o_txt = str(om.get("text") or "").strip()[:40]
                o_atts = om.get("attachments") or []
                att_names = [str(a.get("name") or "") for a in o_atts if a.get("name")]
                matched_idx = -1
                for idx, lm in enumerate(live_copy):
                    if idx in used or lm.get("role") != "user":
                        continue
                    l_txt = str(lm.get("text") or "")
                    if (o_txt and o_txt in l_txt) or (att_names and any(an in l_txt for an in att_names)):
                        matched_idx = idx
                        break
                if matched_idx >= 0:
                    used.add(matched_idx)
                    live_copy[matched_idx]["attachments"] = o_atts
                else:
                    live_copy.append(copy.deepcopy(om))
        if old_pending_users and (new_status in ("running", "error")):
            for pm in old_pending_users[-2:]:
                p_txt = str(pm.get("text") or "").strip()[:36]
                if not p_txt:
                    continue
                exists = any(lm.get("role") == "user" and p_txt in str(lm.get("text") or "") for lm in live_copy[-8:])
                if not exists:
                    # 保持在错误/运行中 assistant 卡片之前，符合真实对话顺序
                    if live_copy and live_copy[-1].get("role") == "assistant" and live_copy[-1].get("status") in ("running", "error"):
                        live_copy.insert(len(live_copy) - 1, copy.deepcopy(pm))
                    else:
                        live_copy.append(copy.deepcopy(pm))
        merged: List[Dict[str, Any]] = []
        if router_cards:
            merged.extend(router_cards[:1])
        merged.extend(live_copy)
        task["messages"] = merged
        last_txt = ""
        for lm in reversed(live_copy):
            if lm.get("text"):
                last_txt = str(lm["text"]).replace("\n", " ")[:90]
                break
        if last_txt:
            task["lastPreview"] = last_txt
        changed = True

    if polled.get("artifacts") is not None:
        task["artifacts"] = polled["artifacts"]
        changed = True
    if _enrich_task_artifacts(task):
        changed = True
    if polled.get("summary") and (not task.get("title") or task["title"].startswith("会话 ")):
        task["title"] = polled["summary"][:80]
        changed = True
    if polled.get("archived") is not None and bool(polled["archived"]) != bool(task.get("archived")):
        if polled.get("source") == "rpc+transcript":
            task["archived"] = bool(polled["archived"])
            changed = True
    return changed


def get_task_detail(task_id: str, refresh: bool = True) -> Dict[str, Any]:
    adapters = _build_adapters()
    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task:
            return {"ok": False, "error": f"找不到任务：{task_id}"}
        if refresh and task.get("kind") == "single" and task.get("sessionId"):
            if _refresh_single_task_locked(task, adapters):
                _save_state(st)
        return {"ok": True, "task": copy.deepcopy(task)}


def import_native_session(harness_id: str, session_id: str) -> Dict[str, Any]:
    adapters = _build_adapters()
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "缺少原生会话 ID"}

    with _LOCK:
        st = _load_state()
        _sync_projects_locked(st, adapters)
        for existing in st["tasks"]:
            if existing.get("kind") == "single" and existing.get("harness") == harness_id and existing.get("sessionId") == sid:
                _refresh_single_task_locked(existing, adapters)
                _save_state(st)
                return {"ok": True, "task": copy.deepcopy(existing), "existed": True}

        sessions = ad.list_sessions(include_archived=True)
        meta = next((s for s in sessions if s.get("id") == sid), {})
        proj = _find_project(st, meta.get("projectId") or "")
        polled = ad.poll_status(sid)
        msgs = polled.get("messages") or []
        last_prev = ""
        for lm in reversed(msgs):
            if lm.get("text"):
                last_prev = str(lm["text"]).replace("\n", " ")[:90]
                break
        mm = ad.list_models_and_modes()
        pm = ad.list_permissions()

        task = {
            "id": _uid("t"),
            "kind": "single",
            "title": str(meta.get("title") or polled.get("summary") or f"会话 {sid[:8]}")[:80],
            "projectId": proj.get("id") or "",
            "projectName": proj.get("name") or "",
            "harness": harness_id,
            "sessionId": sid,
            "model": mm.get("defaultModel") or "",
            "mode": mm.get("defaultMode") or "",
            "permission": pm.get("defaultPerm") or "",
            "teamEnabled": False,
            "status": "running" if "RUNNING" in str(polled.get("runState") or meta.get("status") or "") else "completed",
            "archived": bool(polled.get("archived") or meta.get("archived")),
            "syncedNative": True,
            "cotSource": polled.get("cotSource") or ad.cot_support,
            "messages": msgs,
            "artifacts": polled.get("artifacts") or [],
            "lastPreview": last_prev or f"已从 {ad.name} 同步原生会话",
            "createdAt": _now_iso(),
            "updatedAt": _now_hm(),
        }
        _enrich_task_artifacts(task)
        st["tasks"].insert(0, task)
        _save_state(st)
        return {"ok": True, "task": copy.deepcopy(task), "existed": False}


def _master_route_decision(prompt: str, harness: str, model: str, mode: str, permission: str, auto_route: bool) -> Dict[str, Any]:
    cfg = get_config(mask_secret=True)
    mcfg = cfg.get("masterAi") or {}
    label = f"Antigravity · {mcfg.get('model') or 'Gemini Helium'}"
    if not auto_route:
        return {
            "role": "router",
            "masterLabel": label,
            "targetHarness": harness,
            "model": model,
            "mode": mode,
            "permission": permission,
            "reason": "按用户显式指定的目标 Harness、模型、档位与权限直接派发。",
            "createdAt": _now_iso(),
        }
    return {
        "role": "router",
        "masterLabel": label,
        "targetHarness": harness,
        "model": model,
        "mode": mode,
        "permission": permission,
        "reason": f"中台主 AI 已解析需求并匹配执行参数（{harness} / {model} / {mode} / {permission}），默认在客户端前端可见会话内推进。",
        "createdAt": _now_iso(),
    }


def _clean_attachments_list(raw_atts: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_atts, list):
        return []
    out: List[Dict[str, Any]] = []
    uploads_root = os.path.abspath(HUB_UPLOADS_DIR)
    for item in raw_atts[:16]:
        if not isinstance(item, dict):
            continue
        raw_p = str(item.get("path") or "").strip()
        if not raw_p:
            continue
        abs_p = os.path.normpath(os.path.abspath(raw_p))
        try:
            in_uploads = os.path.commonpath([uploads_root, abs_p]) == uploads_root
        except ValueError:
            in_uploads = False
        if not in_uploads:
            continue
        rel = os.path.relpath(abs_p, uploads_root).replace("\\", "/")
        name = str(item.get("name") or os.path.basename(abs_p))[:120]
        mime = str(item.get("mime") or mimetypes.guess_type(name)[0] or "application/octet-stream")[:100]
        ext = os.path.splitext(name)[1].lower()
        kind = str(item.get("kind") or ("image" if (mime.startswith("image/") or ext in _IMAGE_EXTS) else ("text" if ext in _TEXT_EXTS else "file")))
        size = 0
        try:
            size = int(item.get("size") or (os.path.getsize(abs_p) if os.path.isfile(abs_p) else 0))
        except Exception:
            size = 0
        out.append({
            "id": str(item.get("id") or _uid("att")),
            "name": name,
            "rel": rel,
            "path": abs_p,
            "mime": mime,
            "size": size,
            "kind": kind,
            "url": f"/api/hub/attachments/{urllib.parse.quote(rel, safe='/')}",
        })
    return out


def _fmt_size_kb(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{max(0.1, size_bytes / 1024.0):.1f} KB"


def _format_prompt_with_attachments(prompt: str, attachments: List[Dict[str, Any]]) -> Tuple[str, List[str]]:
    base = str(prompt or "").strip()
    if not attachments:
        return base, []
    lines = ["[附件文件]"]
    extra_dirs: List[str] = []
    seen_dirs = set()
    for a in attachments:
        ap = a.get("path") or ""
        nm = a.get("name") or os.path.basename(ap)
        mime = a.get("mime") or "application/octet-stream"
        sz = _fmt_size_kb(int(a.get("size") or 0))
        lines.append(f"- {nm} ({mime}, {sz}): {ap}")
        parent = os.path.dirname(ap)
        if parent and os.path.isdir(parent) and parent.lower() not in seen_dirs:
            seen_dirs.add(parent.lower())
            extra_dirs.append(parent)
    head = base if base else "请结合以下附件进行处理："
    return head + "\n\n" + "\n".join(lines), extra_dirs


def _call_adapter_method(fn, *args, extra_dirs: Optional[List[str]] = None, **kwargs):
    try:
        sig = inspect.signature(fn)
        if "extra_dirs" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs["extra_dirs"] = extra_dirs
    except Exception:
        pass
    return fn(*args, **kwargs)


def save_attachment(name: str, mime: str, data_b64: str) -> Dict[str, Any]:
    raw_b64 = str(data_b64 or "").strip()
    if not raw_b64:
        return {"ok": False, "error": "缺少文件内容"}
    if "," in raw_b64 and raw_b64[:40].lower().startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(raw_b64, validate=False)
    except Exception:
        return {"ok": False, "error": "文件内容 Base64 解码失败"}
    if not raw:
        return {"ok": False, "error": "附件内容为空"}
    if len(raw) > HUB_UPLOAD_MAX_BYTES:
        return {"ok": False, "error": "单个附件不能超过 20 MB"}

    orig_name = os.path.basename(str(name or "attachment.bin").replace("\\", "/")).strip() or "attachment.bin"
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", orig_name).strip(" .") or "attachment.bin"
    stem, ext = os.path.splitext(safe_name)
    if len(safe_name) > 80:
        safe_name = stem[: max(12, 80 - len(ext))] + ext
    ext_l = ext.lower()

    clean_mime = str(mime or mimetypes.guess_type(safe_name)[0] or "application/octet-stream").strip()[:100]
    if clean_mime.startswith("image/") or ext_l in _IMAGE_EXTS:
        kind = "image"
    elif ext_l in _TEXT_EXTS or clean_mime.startswith("text/"):
        kind = "text"
    else:
        kind = "file"

    day = datetime.datetime.now().strftime("%Y%m%d")
    day_dir = os.path.join(HUB_UPLOADS_DIR, day)
    os.makedirs(day_dir, exist_ok=True)
    saved_name = f"{uuid.uuid4().hex[:8]}_{safe_name}"
    abs_path = os.path.normpath(os.path.abspath(os.path.join(day_dir, saved_name)))
    uploads_root = os.path.abspath(HUB_UPLOADS_DIR)
    if os.path.commonpath([uploads_root, abs_path]) != uploads_root:
        return {"ok": False, "error": "非法文件名"}

    with open(abs_path, "wb") as f:
        f.write(raw)

    rel = f"{day}/{saved_name}"
    return {
        "ok": True,
        "attachment": {
            "id": _uid("att"),
            "name": orig_name[:120],
            "rel": rel,
            "path": abs_path,
            "mime": clean_mime,
            "size": len(raw),
            "kind": kind,
            "url": f"/api/hub/attachments/{urllib.parse.quote(rel, safe='/')}",
        },
    }


def get_attachment_file(rel_path: str) -> Dict[str, Any]:
    clean_rel = str(rel_path or "").replace("\\", "/").lstrip("/").strip()
    if not clean_rel or ".." in clean_rel.split("/"):
        return {"ok": False, "status": 403, "error": "非法路径"}
    uploads_root = os.path.abspath(HUB_UPLOADS_DIR)
    abs_path = os.path.normpath(os.path.abspath(os.path.join(uploads_root, clean_rel)))
    try:
        inside = os.path.commonpath([uploads_root, abs_path]) == uploads_root
    except ValueError:
        inside = False
    if not inside:
        return {"ok": False, "status": 403, "error": "禁止越权访问"}
    if not os.path.isfile(abs_path):
        return {"ok": False, "status": 404, "error": "附件不存在"}
    guessed = mimetypes.guess_type(abs_path)[0] or "application/octet-stream"
    return {"ok": True, "path": abs_path, "mime": guessed, "name": os.path.basename(abs_path)}


def create_single_task(payload: Dict[str, Any]) -> Dict[str, Any]:
    adapters = _build_adapters()
    harness_id = str(payload.get("harness") or "antigravity")
    ad = adapters.get(harness_id)
    if not ad:
        return {"ok": False, "error": f"未知 Harness：{harness_id}"}

    prompt = str(payload.get("prompt") or "").strip()
    attachments = _clean_attachments_list(payload.get("attachments"))
    if not prompt and not attachments:
        return {"ok": False, "error": "请输入任务需求或添加附件"}

    dispatched_prompt, extra_dirs = _format_prompt_with_attachments(prompt, attachments)
    display_text = prompt or f"请结合 {len(attachments)} 个附件进行处理"

    project_id = str(payload.get("projectId") or "")
    model = str(payload.get("model") or "").strip()
    mode = str(payload.get("mode") or "").strip()
    permission = str(payload.get("permission") or "").strip()
    session_mode = str(payload.get("sessionMode") or "new")
    resume_sid = str(payload.get("resumeSessionId") or "").strip()
    team_enabled = bool(payload.get("teamEnabled"))
    auto_route = bool(payload.get("autoRoute", True))
    default_title = prompt.splitlines()[0][:40] if prompt else f"附件：{attachments[0]['name'][:34]}"
    title = str(payload.get("title") or default_title or "新建任务").strip()

    with _LOCK:
        st = _load_state()
        _sync_projects_locked(st, adapters)
        proj = _find_project(st, project_id)

    if session_mode == "resume" and resume_sid:
        res = _call_adapter_method(
            ad.resume_session,
            resume_sid,
            dispatched_prompt,
            model=model,
            mode=mode,
            permission=permission,
            title=title,
            extra_dirs=extra_dirs,
        )
    else:
        res = _call_adapter_method(
            ad.create_session,
            project=proj,
            title=title,
            model=model,
            mode=mode,
            permission=permission,
            team_enabled=team_enabled,
            prompt=dispatched_prompt,
            tags=["workbench-hub", proj.get("name") or "default"],
            extra_dirs=extra_dirs,
        )

    if not res.get("ok"):
        return {"ok": False, "adapterResult": res, "error": res.get("error") or "派发失败", "needConfig": bool(res.get("needConfig"))}

    sid = str(res.get("sessionId") or resume_sid or "")
    decision = _master_route_decision(display_text, harness_id, model, mode, permission, auto_route)
    user_msg: Dict[str, Any] = {"role": "user", "text": display_text, "createdAt": _now_iso()}
    if attachments:
        user_msg["attachments"] = attachments
    init_msgs: List[Dict[str, Any]] = [decision, user_msg]
    if isinstance(res.get("assistantMessage"), dict):
        init_msgs.append(res["assistantMessage"])
    task = {
        "id": _uid("t"),
        "kind": "single",
        "title": title,
        "projectId": proj.get("id") or "",
        "projectName": proj.get("name") or "",
        "harness": harness_id,
        "sessionId": sid,
        "model": model or res.get("modelUsed") or "",
        "mode": mode,
        "permission": permission,
        "teamEnabled": team_enabled,
        "status": res.get("initialStatus") or "running",
        "archived": False,
        "syncedNative": bool(res.get("syncedNative")),
        "cotSource": ad.cot_support,
        "messages": init_msgs,
        "artifacts": [],
        "lastPreview": (str(res["assistantMessage"].get("text") or "")[:90] if isinstance(res.get("assistantMessage"), dict) else display_text.replace("\n", " ")[:90]),
        "createdAt": _now_iso(),
        "updatedAt": _now_hm(),
    }
    with _LOCK:
        st = _load_state()
        st["tasks"].insert(0, task)
        _save_state(st)
    return {"ok": True, "task": copy.deepcopy(task), "adapterResult": res}


def update_task_model(task_id: str, model: str) -> Dict[str, Any]:
    new_model = str(model or "").strip()
    if not new_model:
        return {"ok": False, "error": "模型不能为空"}
    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task:
            return {"ok": False, "error": f"找不到任务：{task_id}"}
        if task.get("archived"):
            return {"ok": False, "error": "已归档任务不可修改模型"}
        if task.get("kind") != "single":
            return {"ok": False, "error": "仅单 Harness 任务支持直接切换会话模型"}
        task["model"] = new_model
        task["updatedAt"] = _now_hm()
        _save_state(st)
        return {"ok": True, "task": copy.deepcopy(task)}


def send_task_message(task_id: str, text: str, attachments: Optional[List[Dict[str, Any]]] = None, model: str = "") -> Dict[str, Any]:
    msg = str(text or "").strip()
    clean_atts = _clean_attachments_list(attachments)
    if not msg and not clean_atts:
        return {"ok": False, "error": "请输入指令内容或添加附件"}
    dispatched_msg, extra_dirs = _format_prompt_with_attachments(msg, clean_atts)
    display_text = msg or f"发送了 {len(clean_atts)} 个附件"
    adapters = _build_adapters()

    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task:
            return {"ok": False, "error": f"找不到任务：{task_id}"}
        if task.get("archived"):
            return {"ok": False, "error": "该任务已归档，请先点击「取消归档」再继续发送指令"}

        if task.get("kind") == "single":
            ad = adapters.get(task.get("harness") or "")
            if not ad:
                return {"ok": False, "error": "目标 Harness 适配器不存在"}
            if str(model or "").strip():
                task["model"] = str(model).strip()
            sid = task.get("sessionId") or ""
            res = _call_adapter_method(
                ad.resume_session,
                sid,
                dispatched_msg,
                model=task.get("model") or "",
                mode=task.get("mode") or "",
                permission=task.get("permission") or "",
                title=task.get("title") or "",
                extra_dirs=extra_dirs,
            )
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error") or "续接发送失败", "needConfig": bool(res.get("needConfig"))}
            user_entry: Dict[str, Any] = {"role": "user", "text": display_text, "createdAt": _now_iso(), "localPending": not isinstance(res.get("assistantMessage"), dict)}
            if clean_atts:
                user_entry["attachments"] = clean_atts
            task.setdefault("messages", []).append(user_entry)
            if isinstance(res.get("assistantMessage"), dict):
                task["messages"].append(res["assistantMessage"])
            task["status"] = res.get("initialStatus") or "running"
            task["lastError"] = ""
            task["lastPreview"] = display_text.replace("\n", " ")[:90]
            task["updatedAt"] = _now_hm()
            _save_state(st)
            return {"ok": True, "task": copy.deepcopy(task), "adapterResult": res}

        # Swarm 协作任务：统一交给 @coordinator 追问并记录到共享留言板
        posts = task.setdefault("swarmPosts", [])
        user_post: Dict[str, Any] = {
            "seq": len(posts) + 1,
            "kind": "user",
            "from": "你",
            "fromHarness": "user",
            "to": "@coordinator",
            "tag": "新指令",
            "body": display_text,
            "time": _now_hm(),
        }
        if clean_atts:
            user_post["attachments"] = clean_atts
        posts.append(user_post)
        members = task.get("members") or []
        target_member = None
        msg_low = msg.lower()
        for m in members:
            hnd = str(m.get("handle") or "").strip()
            nm = str(m.get("name") or "").strip()
            if (hnd and f"@{hnd.lower()}" in msg_low) or (nm and f"@{nm.lower()}" in msg_low):
                target_member = m
                break

        if target_member:
            route_target = _role_label(target_member)
            posts.append({
                "seq": len(posts) + 1,
                "kind": "dispatch",
                "from": "@coordinator",
                "fromHarness": "antigravity",
                "to": route_target,
                "tag": "主AI分发",
                "body": f"收到追加指令，已按原会话上下文定向派发给 {route_target}：\n{dispatched_msg}",
                "time": _now_hm(),
            })
            target_member["status"] = "working"
            task["status"] = "running"
            task["lastPreview"] = f"你 → @coordinator：{display_text[:60]}"
            task["updatedAt"] = _now_hm()
            _save_state(st)
            threading.Thread(
                target=_run_collab_followup,
                args=(task_id, target_member["id"], dispatched_msg, extra_dirs),
                daemon=True,
            ).start()
            return {"ok": True, "task": copy.deepcopy(task)}

        posts.append({
            "seq": len(posts) + 1,
            "kind": "dispatch",
            "from": "@coordinator",
            "fromHarness": "antigravity",
            "to": "@team",
            "tag": "主AI分发",
            "body": f"收到追加指令，已按工作流编排发起新一轮跨 Harness 协作：\n{dispatched_msg}",
            "time": _now_hm(),
        })
        task["status"] = "running"
        task["lastPreview"] = f"你 → @coordinator：{display_text[:60]}"
        task["updatedAt"] = _now_hm()
        _save_state(st)
        threading.Thread(
            target=_run_collab_worker,
            args=(task_id, "start", dispatched_msg),
            daemon=True,
        ).start()
        return {"ok": True, "task": copy.deepcopy(task)}


def archive_task(task_id: str, archived: bool = True) -> Dict[str, Any]:
    adapters = _build_adapters()
    sync_results: List[Dict[str, Any]] = []
    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task:
            return {"ok": False, "error": f"找不到任务：{task_id}"}

        if task.get("kind") == "single":
            hid = task.get("harness") or ""
            sid = task.get("sessionId") or ""
            ad = adapters.get(hid)
            if ad and sid:
                r = ad.archive_session(sid, archived=bool(archived))
                sync_results.append({
                    "harness": hid,
                    "sessionId": sid,
                    "syncedNative": bool(r.get("syncedNative")),
                    "message": r.get("message") or r.get("error") or "",
                })
        else:
            for m in task.get("members") or []:
                hid = m.get("harness") or ""
                sid = m.get("sessionId") or ""
                ad = adapters.get(hid)
                if ad and sid:
                    r = ad.archive_session(sid, archived=bool(archived))
                    sync_results.append({
                        "harness": hid,
                        "handle": m.get("handle") or "",
                        "sessionId": sid,
                        "syncedNative": bool(r.get("syncedNative")),
                        "message": r.get("message") or r.get("error") or "",
                    })
                else:
                    sync_results.append({
                        "harness": hid,
                        "handle": m.get("handle") or "",
                        "sessionId": sid or "(未建会话)",
                        "syncedNative": False,
                        "message": "仅中台归档（未关联原生会话）",
                    })

        task["archived"] = bool(archived)
        task["updatedAt"] = _now_hm()
        _save_state(st)
        return {"ok": True, "task": copy.deepcopy(task), "syncResults": sync_results}


def plan_collab(goal: str, project_id: str = "") -> Dict[str, Any]:
    g = str(goal or "").strip()
    if not g:
        return {"ok": False, "error": "请先输入跨 Harness 协作总目标"}

    # 优先使用全局 AI（如已配置）生成 JSON 编排
    adapters = _build_adapters()
    ai_cfg = ai_service.get_config(mask_secret=False)
    if ai_cfg.get("apiKey"):
        sys_prompt = (
            "你是个人工作台多 Harness 中控台的主协调 AI（Gemini Helium）。"
            "根据用户给出的协作目标，输出严格 JSON（不要 markdown 代码块）："
            '{"title":"简短标题","roles":[{"id":"r1","handle":"feature-dev","name":"角色中文名","harness":"antigravity","model":"Gemini Neon","mode":"High","permission":"安全操作自动 · 高危确认","sessionMode":"new","teamEnabled":true,"prompt":"角色任务说明"}],"edges":[{"id":"e1","from":"start","to":"nd_r1","mode":"派发任务","isFeedback":false,"maxRounds":0}]}。'
            "可选 harness 包含：antigravity、workbuddy、dsh、workbuddy_ai、doubaowork。"
            "可编排 2~3 个不同或相同的角色并包含一条审核打回修改的 isFeedback=true,maxRounds=3 回环边。"
        )
        try:
            r = ai_service.call_ai(sys_prompt, f"协作目标：{g}", max_tokens=2048, temperature=0.3)
            if r.get("ok") and r.get("text"):
                txt = str(r["text"]).strip()
                m = re.search(r"\{[\s\S]*\}", txt)
                if m:
                    parsed = json.loads(m.group(0))
                    roles = parsed.get("roles") or []
                    if isinstance(roles, list) and roles:
                        clean_roles = []
                        for rl in roles[:4]:
                            if not isinstance(rl, dict):
                                continue
                            hid = str(rl.get("harness") or "antigravity")
                            if hid not in adapters:
                                hid = "antigravity"
                            rl_copy = dict(rl)
                            rl_copy["harness"] = hid
                            rm, rmd, rpm = _resolve_role_defaults(adapters[hid], rl_copy)
                            rl_copy["model"] = rm
                            rl_copy["mode"] = rmd
                            rl_copy["permission"] = rpm
                            clean_roles.append(rl_copy)
                        if clean_roles:
                            nodes = [{"id": "start", "kind": "start", "label": "开始 · 总目标", "x": 28, "y": 162}]
                            for i, rl in enumerate(clean_roles):
                                nodes.append({"id": f"nd_{rl['id']}", "kind": "role", "roleId": rl["id"], "x": 280 + i * 260, "y": 162})
                            nodes.append({"id": "end", "kind": "end", "label": "主 AI 聚合交付", "x": 280 + len(clean_roles) * 260, "y": 162})
                            edges = parsed.get("edges") or []
                            return {"ok": True, "source": "ai", "title": parsed.get("title") or g[:30], "roles": clean_roles, "graph": {"nodes": nodes, "edges": edges}}
        except Exception:
            pass

    # 规则规划兜底（零依赖立即可用）
    roles = [
        {
            "id": "r1",
            "handle": "feature-dev",
            "name": "实现与自测",
            "harness": "antigravity",
            "model": "Gemini Neon",
            "mode": "High",
            "permission": "安全操作自动 · 高危确认",
            "sessionMode": "new",
            "teamEnabled": True,
            "prompt": f"围绕协作目标「{g[:120]}」完成核心实现与自检；若被审核打回则按意见修复重交。",
        },
        {
            "id": "r2",
            "handle": "reviewer",
            "name": "独立核对与审核",
            "harness": "antigravity",
            "model": "Gemini Helium",
            "mode": "Medium",
            "permission": "只读规划（Plan）",
            "sessionMode": "new",
            "teamEnabled": False,
            "prompt": f"独立审核 @feature-dev 的改动是否完整满足「{g[:120]}」；有问题请在结论中以 [打回] 开头列出必改点，通过则以 [通过] 开头。",
        },
    ]
    graph = {
        "nodes": [
            {"id": "start", "kind": "start", "label": "开始 · 总目标", "x": 28, "y": 162},
            {"id": "nd_r1", "kind": "role", "roleId": "r1", "x": 282, "y": 162},
            {"id": "nd_r2", "kind": "role", "roleId": "r2", "x": 556, "y": 162},
            {"id": "end", "kind": "end", "label": "主 AI 聚合交付", "x": 822, "y": 162},
        ],
        "edges": [
            {"id": "e1", "from": "start", "to": "nd_r1", "mode": "派发开发任务", "isFeedback": False, "maxRounds": 0},
            {"id": "e2", "from": "nd_r1", "to": "nd_r2", "mode": "提交审核", "isFeedback": False, "maxRounds": 0},
            {"id": "e_fb", "from": "nd_r2", "to": "nd_r1", "mode": "↺ 打回修改", "isFeedback": True, "maxRounds": 3},
            {"id": "e3", "from": "nd_r2", "to": "end", "mode": "审核通过交付", "isFeedback": False, "maxRounds": 0},
        ],
    }
    return {"ok": True, "source": "rule", "title": g[:30], "roles": roles, "graph": graph}


def _append_swarm_post(task_id: str, post: Dict[str, Any], member_updates: Optional[Dict[str, str]] = None, status: str = "") -> None:
    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task:
            return
        posts = task.setdefault("swarmPosts", [])
        post["seq"] = len(posts) + 1
        post.setdefault("time", _now_hm())
        posts.append(post)
        if member_updates:
            for m in task.get("members") or []:
                if m.get("id") in member_updates:
                    m["status"] = member_updates[m["id"]]
        if status:
            task["status"] = status
        task["lastPreview"] = f"{post.get('from')} → {post.get('to')}：{str(post.get('body') or '')[:55]}"
        task["updatedAt"] = _now_hm()
        _save_state(st)


def _resolve_role_defaults(ad: Any, role: Dict[str, Any]) -> Tuple[str, str, str]:
    mm = ad.list_models_and_modes()
    pm = ad.list_permissions()
    models = mm.get("models") or []
    modes = mm.get("modes") or []
    perms = pm.get("permissions") or []
    r_model = str(role.get("model") or "").strip()
    r_mode = str(role.get("mode") or "").strip()
    r_perm = str(role.get("permission") or "").strip()
    if not r_model or (models and r_model not in models):
        # 若前缀 ID 匹配（如 custom-local:k3.1-pro），也视为有效
        prefix_hit = next((m for m in models if m.split(" ", 1)[0] == r_model.split(" ", 1)[0]), "") if r_model else ""
        r_model = prefix_hit or mm.get("defaultModel") or (models[0] if models else "")
    if not r_mode or (modes and r_mode not in modes):
        r_mode = mm.get("defaultMode") or (modes[0] if modes else "")
    if not r_perm or (perms and r_perm not in perms):
        r_perm = pm.get("defaultPerm") or (perms[0] if perms else "")
    return r_model, r_mode, r_perm


def _count_assistant_outputs(polled: Dict[str, Any]) -> int:
    cnt = 0
    for m in polled.get("messages") or []:
        if m.get("role") == "assistant" and (str(m.get("text") or "").strip() or m.get("status") == "error"):
            cnt += 1
    return cnt


def _wait_adapter_turn(ad: Any, sid: str, prev_assistant_count: int, timeout_sec: float = 120.0) -> Tuple[str, Dict[str, Any]]:
    """统一轮询等待任意 Harness（Antigravity / DSH / WorkBuddy / WorkBuddy AI）完成本轮输出。"""
    t0 = time.time()
    deadline = t0 + timeout_sec
    is_ag = (getattr(ad, "id", "") == "antigravity")
    saw_running = False
    cur_sid = sid
    polled = ad.poll_status(cur_sid) if cur_sid else {}
    while time.time() < deadline:
        time.sleep(2.0)
        polled = ad.poll_status(cur_sid)
        if polled.get("sessionId") and polled["sessionId"] != cur_sid:
            cur_sid = str(polled["sessionId"])
        run_state = str(polled.get("runState") or "")
        is_running = "RUNNING" in run_state
        if is_running:
            saw_running = True
        elapsed = time.time() - t0
        cur_cnt = _count_assistant_outputs(polled)
        last_msg = None
        for m in reversed(polled.get("messages") or []):
            if m.get("role") == "assistant":
                last_msg = m
                break
        if last_msg and last_msg.get("status") == "error":
            return cur_sid, polled
        if is_ag:
            if cur_cnt > prev_assistant_count and not is_running:
                return cur_sid, polled
            if saw_running and not is_running:
                return cur_sid, polled
            if elapsed >= 8.0 and not is_running and cur_cnt > prev_assistant_count:
                return cur_sid, polled
        else:
            if not is_running and (cur_cnt > prev_assistant_count or saw_running or elapsed >= 4.0):
                return cur_sid, polled
    return cur_sid, polled


def _extract_last_assistant(polled: Dict[str, Any]) -> Tuple[str, str, bool]:
    for lm in reversed(polled.get("messages") or []):
        if lm.get("role") == "assistant":
            txt = str(lm.get("text") or "").strip()
            th = str(lm.get("thinking") or "").strip()
            is_err = (lm.get("status") == "error")
            if txt or is_err:
                return txt[:1200], th[:1500], is_err
    return "", "", False


def _run_collab_followup(task_id: str, member_id: str, dispatched_msg: str, extra_dirs: Optional[List[str]] = None) -> None:
    """后台执行 Swarm 追加指令，兼容全部 4 端 Harness 并在完成后将真实回复写回留言板。"""
    try:
        adapters = _build_adapters()
        with _LOCK:
            st = _load_state()
            task = _find_task(st, task_id)
            if not task:
                return
            role = next((m for m in (task.get("members") or []) if m.get("id") == member_id), None)
            if not role:
                return
            role_copy = copy.deepcopy(role)
            proj = _find_project(st, task.get("projectId") or "")
        hid = role_copy.get("harness") or "antigravity"
        ad = adapters.get(hid)
        if not ad:
            _append_swarm_post(
                task_id,
                {
                    "kind": "reject",
                    "from": "@coordinator",
                    "fromHarness": "antigravity",
                    "to": "你",
                    "tag": "执行失败",
                    "body": f"找不到目标 Harness 适配器：{hid}",
                },
                member_updates={member_id: "waiting"},
                status="waiting_gate",
            )
            return

        r_model, r_mode, r_perm = _resolve_role_defaults(ad, role_copy)
        sid = str(role_copy.get("sessionId") or "")
        r_lbl = _role_label(role_copy)
        prev_cnt = _count_assistant_outputs(ad.poll_status(sid)) if sid else 0
        prompt = (
            "【个人工作台 · 跨 Harness 中台转接协作协议】\n"
            f"- 你的角色：{r_lbl} · {ad.name}\n"
            "- 不同 Harness 之间由【个人工作台中台】统一转接消息；请勿调用自身内置的 `send_message` / `SendMessage` / `swarm` 工具，直接在回复正文输出即可。\n\n"
            f"[Swarm @coordinator 追加指令]\n{dispatched_msg}"
        )
        res, prev_cnt = _dispatch_role_with_lock_fallback(
            task_id,
            ad,
            role_copy,
            proj,
            prompt,
            r_model,
            r_mode,
            r_perm,
            prev_cnt,
            extra_dirs=extra_dirs,
        )
        if not res.get("ok"):
            _append_swarm_post(
                task_id,
                {
                    "kind": "reject",
                    "from": r_lbl,
                    "fromHarness": hid,
                    "to": "@coordinator",
                    "tag": "执行失败",
                    "body": f"{ad.name} 返回错误：{res.get('error') or '未知错误'}",
                },
                member_updates={member_id: "waiting"},
                status="waiting_gate",
            )
            return

        sid = str(res.get("sessionId") or sid)
        with _LOCK:
            st = _load_state()
            tk = _find_task(st, task_id)
            if tk:
                for m in tk.get("members") or []:
                    if m.get("id") == member_id:
                        m["sessionId"] = sid
                _save_state(st)

        sid, polled = _wait_adapter_turn(ad, sid, prev_cnt, timeout_sec=120.0)
        with _LOCK:
            st = _load_state()
            tk = _find_task(st, task_id)
            if tk:
                for m in tk.get("members") or []:
                    if m.get("id") == member_id:
                        m["sessionId"] = sid
                _save_state(st)

        last_msg, thinking, is_err = _extract_last_assistant(polled)
        if is_err or not last_msg:
            _append_swarm_post(
                task_id,
                {
                    "kind": "reject",
                    "from": r_lbl,
                    "fromHarness": hid,
                    "to": "@coordinator",
                    "tag": "执行失败",
                    "thinking": thinking,
                    "sessionId": sid,
                    "body": last_msg or f"{ad.name} 在超时时间内未返回有效回复（#{sid[:12]}）。",
                },
                member_updates={member_id: "waiting"},
                status="waiting_gate",
            )
            return

        _append_swarm_post(
            task_id,
            {
                "kind": "done",
                "from": r_lbl,
                "fromHarness": hid,
                "to": "@coordinator",
                "tag": "追问完成",
                "thinking": thinking,
                "sessionId": sid,
                "body": last_msg,
            },
            member_updates={member_id: "done"},
            status="completed",
        )
    except Exception as exc:
        _append_swarm_post(
            task_id,
            {
                "kind": "reject",
                "from": "@coordinator",
                "fromHarness": "antigravity",
                "to": "你",
                "tag": "执行异常",
                "body": f"追加指令执行异常：{exc}",
            },
            member_updates={member_id: "waiting"},
            status="waiting_gate",
        )


def _role_label(role: Dict[str, Any]) -> str:
    nm = str(role.get("name") or "").strip()
    hd = str(role.get("handle") or "role").strip()
    if nm and nm != hd:
        return f"{nm} (@{hd})"
    return f"@{hd}"


def _find_role_by_token(token: str, roles_by_id: Dict[str, Dict[str, Any]], exclude_rid: str = "") -> Optional[Dict[str, Any]]:
    tok = str(token or "").strip().lstrip("@").lower()
    if not tok:
        return None
    for rid, rl in roles_by_id.items():
        if rid == exclude_rid:
            continue
        nm = str(rl.get("name") or "").strip().lower()
        hd = str(rl.get("handle") or "").strip().lower()
        if tok == hd or (nm and tok == nm):
            return rl
    return None


def _build_swarm_role_prompt(
    role: Dict[str, Any],
    adapter_name: str,
    goal: str,
    all_roles: List[Dict[str, Any]],
    adapters: Dict[str, Any],
    downstream_labels: List[str],
    feedback_labels: List[str],
    incoming_msgs: List[Tuple[str, str]],
) -> str:
    roster_lines = []
    for m in all_roles:
        h_obj = adapters.get(m.get("harness") or "")
        h_nm = h_obj.name if h_obj else str(m.get("harness") or "")
        roster_lines.append(f"- {_role_label(m)} · {h_nm}")
    roster_lines.append("- 中台主AI（@coordinator）")

    ds_txt = "、".join(downstream_labels) if downstream_labels else "汇总至中台主AI（@coordinator）"
    fb_txt = f"；可打回修改目标：{'、'.join(feedback_labels)}" if feedback_labels else ""

    inbox_block = ""
    if incoming_msgs:
        items = []
        for sender_lbl, body in incoming_msgs[-5:]:
            items.append(f"【来自 {sender_lbl}】\n{body[:1500]}")
        inbox_block = "\n\n--- 📥 中台为你转接的入站消息 ---\n" + "\n\n".join(items)
    else:
        inbox_block = "\n\n--- 📥 中台为你转接的入站消息 ---\n（你是本轮首棒，暂无上游角色消息，请直接围绕总目标与本角色任务输出。）"

    return (
        "【个人工作台 · 跨 Harness 中台转接协作协议】\n"
        f"- 你的角色：{_role_label(role)} · {adapter_name}\n"
        f"- 协作总目标：{goal}\n"
        "- 团队成员：\n" + "\n".join(roster_lines) + "\n"
        f"- 你的下游流向：{ds_txt}{fb_txt}\n"
        "- **重要规则**：不同 Harness 之间由【个人工作台中台】统一自动转接消息。"
        "请**不要**调用你自身内置的 `send_message` / `SendMessage` / `swarm` 等跨代理通信工具（那些仅限同一客户端内部使用）。"
        "你只需在最终回复正文中直接写出你要发送给对端或汇报给中台主AI的内容，中台会在你本轮回复结束后自动把正文转接投递给下游节点！\n"
        "- 如需中台把本轮回复**额外回传/转接**给指定角色（例如回传给上游确认），请在回复中写上 `[转接@角色名]`（如 `[转接@A]`）；"
        "如需审核打回上游重做，请以 `[打回]` 开头。\n"
        f"\n--- 🎯 本角色任务说明 ---\n{role.get('prompt') or ''}"
        f"{inbox_block}"
    )


def _is_session_lock_error(res: Dict[str, Any]) -> bool:
    if not isinstance(res, dict):
        return False
    if res.get("sessionLocked"):
        return True
    err_l = str(res.get("error") or "").lower()
    return ("active write handle" in err_l or "already owned" in err_l or "独占写锁" in err_l)


def _dispatch_role_with_lock_fallback(
    task_id: str,
    ad: Any,
    role: Dict[str, Any],
    proj: Dict[str, Any],
    full_prompt: str,
    r_model: str,
    r_mode: str,
    r_perm: str,
    prev_cnt: int,
    extra_dirs: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], int]:
    sid = str(role.get("sessionId") or "")
    r_lbl = _role_label(role)
    if sid:
        res = _call_adapter_method(
            ad.resume_session,
            sid,
            full_prompt,
            model=r_model,
            mode=r_mode,
            permission=r_perm,
            extra_dirs=extra_dirs,
        )
        if not res.get("ok") and _is_session_lock_error(res):
            cont_prompt = (
                f"（注：原 {ad.name} 会话 #{sid[:12]} 正被桌面端打开占用写锁，中台已自动续建本新会话继续本轮协作。）\n\n"
                + full_prompt
            )
            res2 = _call_adapter_method(
                ad.create_session,
                project=proj,
                title=f"[Swarm续] {r_lbl}",
                model=r_model,
                mode=r_mode,
                permission=r_perm,
                team_enabled=bool(role.get("teamEnabled")),
                prompt=cont_prompt,
                tags=["workbench-swarm", str(role.get("handle") or "role")],
                extra_dirs=extra_dirs,
            )
            if res2.get("ok"):
                _append_swarm_post(
                    task_id,
                    {
                        "kind": "dispatch",
                        "from": "@coordinator",
                        "fromHarness": "antigravity",
                        "to": r_lbl,
                        "tag": "🔄 自动续建会话",
                        "body": f"原 {ad.name} 会话（#{sid[:12]}）正被桌面端占用写锁，已自动续建新会话继续执行。",
                    },
                )
                return res2, 0
            return res2, prev_cnt
        return res, prev_cnt

    res = _call_adapter_method(
        ad.create_session,
        project=proj,
        title=f"[Swarm] {r_lbl}",
        model=r_model,
        mode=r_mode,
        permission=r_perm,
        team_enabled=bool(role.get("teamEnabled")),
        prompt=full_prompt,
        tags=["workbench-swarm", str(role.get("handle") or "role")],
        extra_dirs=extra_dirs,
    )
    return res, 0


def _run_collab_worker(task_id: str, start_node_id: str = "start", round_instruction: str = "") -> None:
    """后台拓扑执行器：按画板连线依次派发节点，采用中台统一转接协议，支持全 4 端真实等待、多分支汇聚、gate 暂停与受控回环/转接。"""
    try:
        adapters = _build_adapters()
        with _LOCK:
            st = _load_state()
            task = _find_task(st, task_id)
            if not task:
                return
            graph = copy.deepcopy(task.get("graph") or {})
            nodes_by_id = {n["id"]: n for n in (graph.get("nodes") or [])}
            all_roles = list(task.get("members") or [])
            roles_by_id = {m["id"]: m for m in all_roles}
            role_node_by_rid = {n["roleId"]: n["id"] for n in (graph.get("nodes") or []) if n.get("kind") == "role" and n.get("roleId")}
            edges = list(graph.get("edges") or [])
            proj = _find_project(st, task.get("projectId") or "")
            goal = str(task.get("goal") or "")

        visited_rounds: Dict[str, int] = {}
        relay_counts: Dict[Tuple[str, str], int] = {}
        relay_only_nodes = set()
        inbox: Dict[str, List[Tuple[str, str]]] = {}
        latest_reply_by_rid: Dict[str, Tuple[str, str]] = {}
        queue = [start_node_id]

        while queue:
            nid = queue.pop(0)
            is_relay_turn = nid in relay_only_nodes
            relay_only_nodes.discard(nid)
            node = nodes_by_id.get(nid)
            if not node:
                continue
            kind = node.get("kind")

            if kind == "start":
                outs = [e for e in edges if e.get("from") == nid and not e.get("isFeedback")]
                for e in outs:
                    tgt = e["to"]
                    if round_instruction and (nodes_by_id.get(tgt) or {}).get("kind") == "role":
                        inbox.setdefault(tgt, []).append(("你（本轮追加指令）", round_instruction))
                    if tgt not in queue:
                        queue.append(tgt)
                continue

            if kind == "gate":
                _append_swarm_post(
                    task_id,
                    {
                        "kind": "reject",
                        "from": "@coordinator",
                        "fromHarness": "antigravity",
                        "to": "你",
                        "tag": "⏸ 人工确认门禁",
                        "gateNodeId": nid,
                        "body": f"流程已在「{node.get('label') or '人工确认门禁'}」暂停，请审核上游产出后点击「✓ 放行继续」。",
                    },
                    status="waiting_gate",
                )
                return

            if kind == "end":
                # 若队列中仍有未执行的非 end 节点，先延后 end，确保所有分支与中台转接全部完成再汇总
                if any((nodes_by_id.get(q) or {}).get("kind") != "end" for q in queue):
                    if not any((nodes_by_id.get(q) or {}).get("kind") == "end" for q in queue):
                        queue.append(nid)
                    continue
                summary_lines = ["全部工作流节点与中台转接已执行完毕，各角色最终交付汇总如下："]
                for m in all_roles:
                    rid_m = m.get("id") or ""
                    h_obj = adapters.get(m.get("harness") or "")
                    h_nm = h_obj.name if h_obj else str(m.get("harness") or "")
                    rep = latest_reply_by_rid.get(rid_m)
                    if rep:
                        snippet = rep[1].replace("\n", " ")[:140]
                        summary_lines.append(f"- ✅ {_role_label(m)}（{h_nm}）：{snippet}")
                    else:
                        summary_lines.append(f"- ⚪ {_role_label(m)}（{h_nm}）：未执行")
                _append_swarm_post(
                    task_id,
                    {
                        "kind": "done",
                        "from": "@coordinator",
                        "fromHarness": "antigravity",
                        "to": "你",
                        "tag": "汇总交付",
                        "body": "\n".join(summary_lines),
                    },
                    status="completed",
                )
                return

            if kind == "role":
                rid = node.get("roleId") or ""
                role = roles_by_id.get(rid)
                if not role:
                    continue
                hid = role.get("harness") or "antigravity"
                ad = adapters.get(hid)
                if not ad:
                    _append_swarm_post(
                        task_id,
                        {
                            "kind": "reject",
                            "from": _role_label(role),
                            "fromHarness": hid,
                            "to": "@coordinator",
                            "tag": "执行失败",
                            "body": f"找不到目标 Harness 适配器：{hid}",
                        },
                        member_updates={rid: "waiting"},
                        status="waiting_gate",
                    )
                    return

                r_model, r_mode, r_perm = _resolve_role_defaults(ad, role)
                role["model"] = r_model
                role["mode"] = r_mode
                role["permission"] = r_perm

                if not ad.is_process_running():
                    ad.wake_app()

                outs = [e for e in edges if e.get("from") == nid and not e.get("isFeedback")]
                fb_edges = [e for e in edges if e.get("from") == nid and e.get("isFeedback")]
                downstream_labels = []
                for e in outs:
                    tn = nodes_by_id.get(e["to"]) or {}
                    if tn.get("kind") == "role":
                        tr = roles_by_id.get(tn.get("roleId") or "")
                        if tr:
                            downstream_labels.append(_role_label(tr))
                    elif tn.get("kind") == "end":
                        downstream_labels.append("中台主AI（@coordinator）")
                    elif tn.get("kind") == "gate":
                        downstream_labels.append(f"人工门禁（{tn.get('label') or '确认'}）")
                feedback_labels = []
                for e in fb_edges:
                    tn = nodes_by_id.get(e["to"]) or {}
                    tr = roles_by_id.get(tn.get("roleId") or "")
                    if tr:
                        feedback_labels.append(_role_label(tr))

                node_inbox = inbox.pop(nid, [])
                full_prompt = _build_swarm_role_prompt(
                    role=role,
                    adapter_name=ad.name,
                    goal=goal,
                    all_roles=all_roles,
                    adapters=adapters,
                    downstream_labels=downstream_labels,
                    feedback_labels=feedback_labels,
                    incoming_msgs=node_inbox,
                )

                _append_swarm_post(
                    task_id,
                    {
                        "kind": "dispatch",
                        "from": "@coordinator",
                        "fromHarness": "antigravity",
                        "to": _role_label(role),
                        "tag": "中台派单" if not role.get("sessionId") else "中台续接",
                        "body": f"已通过中台派发给 {ad.name}（{r_model} · {r_perm}）：\n{role.get('prompt')}",
                    },
                    member_updates={rid: "working"},
                )

                sid = str(role.get("sessionId") or "")
                prev_cnt = _count_assistant_outputs(ad.poll_status(sid)) if sid else 0
                res, prev_cnt = _dispatch_role_with_lock_fallback(
                    task_id,
                    ad,
                    role,
                    proj,
                    full_prompt,
                    r_model,
                    r_mode,
                    r_perm,
                    prev_cnt,
                )

                if not res.get("ok"):
                    _append_swarm_post(
                        task_id,
                        {
                            "kind": "reject",
                            "from": _role_label(role),
                            "fromHarness": hid,
                            "to": "@coordinator",
                            "tag": "执行失败",
                            "body": f"{ad.name} 返回错误：{res.get('error') or '未知错误'}",
                        },
                        member_updates={rid: "waiting"},
                        status="waiting_gate",
                    )
                    return

                sid = str(res.get("sessionId") or sid)
                role["sessionId"] = sid
                with _LOCK:
                    st = _load_state()
                    tk = _find_task(st, task_id)
                    if tk:
                        for m in tk.get("members") or []:
                            if m.get("id") == rid:
                                m["sessionId"] = sid
                                m["status"] = "working"
                                m["model"] = r_model
                                m["mode"] = r_mode
                                m["permission"] = r_perm
                        _save_state(st)

                sid, polled = _wait_adapter_turn(ad, sid, prev_cnt, timeout_sec=120.0)
                if sid != role.get("sessionId"):
                    role["sessionId"] = sid
                    with _LOCK:
                        st = _load_state()
                        tk = _find_task(st, task_id)
                        if tk:
                            for m in tk.get("members") or []:
                                if m.get("id") == rid:
                                    m["sessionId"] = sid
                            _save_state(st)

                last_msg, thinking, is_err = _extract_last_assistant(polled)
                if is_err or not last_msg:
                    _append_swarm_post(
                        task_id,
                        {
                            "kind": "reject",
                            "from": _role_label(role),
                            "fromHarness": hid,
                            "to": "@coordinator",
                            "tag": "执行失败",
                            "thinking": thinking,
                            "sessionId": sid,
                            "body": last_msg or f"{ad.name} 在超时时间内未返回有效回复（#{sid[:12]}）。",
                        },
                        member_updates={rid: "waiting"},
                        status="waiting_gate",
                    )
                    return

                sender_full = f"{_role_label(role)} · {ad.name} (#{sid[:8]})"
                latest_reply_by_rid[rid] = (sender_full, last_msg)

                # 检查是否触发打回回环
                is_reject = bool(fb_edges) and ("[打回]" in last_msg or "[REJECT]" in last_msg.upper())
                if is_reject:
                    fb = fb_edges[0]
                    max_r = max(1, min(5, int(fb.get("maxRounds") or 3)))
                    r_key = fb.get("id") or f"{nid}->{fb['to']}"
                    visited_rounds[r_key] = visited_rounds.get(r_key, 0) + 1
                    cur_r = visited_rounds[r_key]
                    target_role = roles_by_id.get(nodes_by_id.get(fb["to"], {}).get("roleId") or "", {})
                    to_label = _role_label(target_role) if target_role else f"@{fb['to']}"
                    if cur_r > max_r:
                        _append_swarm_post(
                            task_id,
                            {
                                "kind": "reject",
                                "from": _role_label(role),
                                "fromHarness": hid,
                                "to": "你",
                                "tag": f"超限转人工（{max_r}轮）",
                                "gateNodeId": nid,
                                "thinking": thinking,
                                "sessionId": sid,
                                "body": f"已达最大打回轮数（{max_r} 轮），暂停交由人工拍板。\n{last_msg}",
                            },
                            member_updates={rid: "waiting"},
                            status="waiting_gate",
                        )
                        return
                    _append_swarm_post(
                        task_id,
                        {
                            "kind": "reject",
                            "from": _role_label(role),
                            "fromHarness": hid,
                            "to": to_label,
                            "tag": f"↺ 打回修改（第 {cur_r}/{max_r} 轮）",
                            "thinking": thinking,
                            "sessionId": sid,
                            "body": last_msg,
                        },
                        member_updates={rid: "waiting"},
                    )
                    inbox.setdefault(fb["to"], []).append((f"{sender_full}（打回修改）", last_msg))
                    queue.append(fb["to"])
                    continue

                _append_swarm_post(
                    task_id,
                    {
                        "kind": "done",
                        "from": _role_label(role),
                        "fromHarness": hid,
                        "to": "@coordinator",
                        "tag": "步骤完成",
                        "thinking": thinking,
                        "sessionId": sid,
                        "body": last_msg,
                    },
                    member_updates={rid: "done"},
                )

                # 检测显式跨 Harness 转接标签：[转接@角色名]
                relayed_targets = set()
                for tok in re.findall(r"\[转接@([^\]\s]+)\]", last_msg):
                    target_role = _find_role_by_token(tok, roles_by_id, exclude_rid=rid)
                    if not target_role:
                        continue
                    t_rid = target_role["id"]
                    if t_rid in relayed_targets:
                        continue
                    t_nid = role_node_by_rid.get(t_rid)
                    if not t_nid:
                        continue
                    pair = (rid, t_rid)
                    if relay_counts.get(pair, 0) >= 2:
                        continue
                    relay_counts[pair] = relay_counts.get(pair, 0) + 1
                    relayed_targets.add(t_rid)
                    _append_swarm_post(
                        task_id,
                        {
                            "kind": "dispatch",
                            "from": _role_label(role),
                            "fromHarness": hid,
                            "to": _role_label(target_role),
                            "tag": f"🔁 中台转接（第 {relay_counts[pair]} 次）",
                            "body": f"中台已将 {_role_label(role)} 的回复自动转接给 {_role_label(target_role)}。",
                        },
                    )
                    inbox.setdefault(t_nid, []).append((f"{sender_full}（中台转接）", last_msg))
                    if t_nid not in queue:
                        queue.append(t_nid)
                        relay_only_nodes.add(t_nid)

                # 若本轮是「中台转接回传确认」唤醒，不再重复向下游扇出触发新一轮派单
                if not is_relay_turn:
                    for e in outs:
                        tgt = e["to"]
                        tgt_node = nodes_by_id.get(tgt) or {}
                        if tgt_node.get("kind") == "role":
                            inbox.setdefault(tgt, []).append((sender_full, last_msg))
                        if tgt not in queue:
                            queue.append(tgt)
                        relay_only_nodes.discard(tgt)
    except Exception as exc:
        _append_swarm_post(
            task_id,
            {
                "kind": "reject",
                "from": "@coordinator",
                "fromHarness": "antigravity",
                "to": "你",
                "tag": "执行异常",
                "body": f"协作工作流执行异常：{exc}",
            },
            status="waiting_gate",
        )


def start_collab(payload: Dict[str, Any]) -> Dict[str, Any]:
    title = str(payload.get("title") or "").strip()
    goal = str(payload.get("goal") or "").strip()
    attachments = _clean_attachments_list(payload.get("attachments"))
    project_id = str(payload.get("projectId") or "")
    roles = payload.get("roles") or []
    graph = payload.get("graph") or {}
    if not goal and not attachments:
        return {"ok": False, "error": "请输入协作总目标或添加附件"}
    if not isinstance(roles, list) or not roles:
        return {"ok": False, "error": "请至少添加一个协作角色"}

    dispatched_goal, _ = _format_prompt_with_attachments(goal, attachments)
    display_goal = goal or f"请结合 {len(attachments)} 个附件完成协作任务"

    adapters = _build_adapters()
    with _LOCK:
        st = _load_state()
        _sync_projects_locked(st, adapters)
        proj = _find_project(st, project_id)
        members = []
        for rl in roles:
            members.append({
                "id": str(rl.get("id") or _uid("r")),
                "handle": str(rl.get("handle") or "role").strip(),
                "name": str(rl.get("name") or "未命名角色").strip(),
                "harness": str(rl.get("harness") or "antigravity"),
                "model": str(rl.get("model") or "Gemini Helium"),
                "mode": str(rl.get("mode") or "Medium"),
                "permission": str(rl.get("permission") or "安全操作自动 · 高危确认"),
                "teamEnabled": bool(rl.get("teamEnabled")),
                "prompt": str(rl.get("prompt") or ""),
                "sessionId": "",
                "status": "waiting",
            })

        first_post: Dict[str, Any] = {
            "seq": 1,
            "kind": "user",
            "from": "你",
            "fromHarness": "user",
            "to": "@coordinator",
            "tag": "启动协作",
            "body": display_goal,
            "time": _now_hm(),
        }
        if attachments:
            first_post["attachments"] = attachments

        task = {
            "id": _uid("c"),
            "kind": "collab",
            "title": title or display_goal[:36],
            "goal": dispatched_goal,
            "projectId": proj.get("id") or "",
            "projectName": proj.get("name") or "",
            "harness": "antigravity",
            "status": "running",
            "archived": False,
            "members": members,
            "graph": graph,
            "swarmPosts": [first_post],
            "lastPreview": f"Swarm 协作启动：{display_goal[:60]}",
            "createdAt": _now_iso(),
            "updatedAt": _now_hm(),
        }
        _enrich_task_artifacts(task)
        st["tasks"].insert(0, task)
        _save_state(st)

    threading.Thread(target=_run_collab_worker, args=(task["id"], "start"), daemon=True).start()
    return {"ok": True, "task": copy.deepcopy(task)}


def resume_collab_gate(task_id: str, node_id: str) -> Dict[str, Any]:
    with _LOCK:
        st = _load_state()
        task = _find_task(st, task_id)
        if not task or task.get("kind") != "collab":
            return {"ok": False, "error": "找不到协作任务"}
        edges = (task.get("graph") or {}).get("edges") or []
        next_nodes = [e["to"] for e in edges if e.get("from") == node_id and not e.get("isFeedback")]
        task["status"] = "running"
        _save_state(st)

    _append_swarm_post(
        task_id,
        {
            "kind": "user",
            "from": "你",
            "fromHarness": "user",
            "to": "@coordinator",
            "tag": "门禁放行",
            "body": "人工确认通过，继续执行后续节点。",
        },
    )
    if next_nodes:
        threading.Thread(target=_run_collab_worker, args=(task_id, next_nodes[0]), daemon=True).start()
    return {"ok": True, "task": copy.deepcopy(task)}


_SAFE_OPEN_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".html", ".htm", ".md", ".txt", ".pdf", ".json", ".csv", ".tsv",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".log", ".xml", ".yaml", ".yml",
    ".mp4", ".mp3", ".wav",
}
_SECRET_FILE_PATTERNS = (
    ".env", "harness_hub_config.json", "global_ai_config.json",
    "desktop_widget_config.json", "config.local.json", "cloud_tokens.json",
    "hub_antigravity_bridge.json", "login data", "cookies", "cookie_store",
    ".pem", ".key", "id_rsa", "\\.git\\", "/.git/",
)


def _allowed_artifact_roots() -> List[str]:
    roots = [
        os.path.normpath(os.path.abspath(ROOT)),
        os.path.normpath(os.path.abspath(HUB_UPLOADS_DIR)),
        os.path.normpath(os.path.abspath(os.path.expanduser(r"~\.gemini\antigravity\brain"))),
        os.path.normpath(os.path.abspath(os.path.expandvars(r"%LOCALAPPDATA%\DoubaoWork\User Data\Default\.doubaowork\agent_mode\workspace\.sessions"))),
    ]
    try:
        st = _load_state()
        for p in st.get("projects") or []:
            pp = str((p or {}).get("path") or "").strip()
            if pp and os.path.isdir(pp):
                roots.append(os.path.normpath(os.path.abspath(pp)))
    except Exception:
        pass
    seen = set()
    uniq = []
    for r in roots:
        kl = r.lower()
        if kl not in seen:
            seen.add(kl)
            uniq.append(r)
    return uniq


def _validate_artifact_path(path: str) -> Tuple[bool, str, str]:
    raw_p = str(path or "").strip()
    if not raw_p:
        return False, "", "缺少文件路径"
    norm = os.path.normpath(os.path.abspath(raw_p))
    low = norm.replace("/", "\\").lower()
    if any(pat in low for pat in _SECRET_FILE_PATTERNS):
        return False, "", "安全边界：禁止访问敏感配置文件或密钥文件"
    allowed = _allowed_artifact_roots()
    in_root = False
    for r in allowed:
        try:
            if os.path.commonpath([r, norm]).lower() == r.lower():
                in_root = True
                break
        except ValueError:
            continue
    if not in_root:
        return False, "", "安全边界：仅允许访问工作台、已登记项目与会话产物目录"
    if not os.path.isfile(norm):
        return False, "", "文件不存在"
    return True, norm, ""


def _enrich_task_artifacts(task: Dict[str, Any]) -> bool:
    """为每条 assistant 消息提取并挂载本机真实产物（图片缩略图 + 文件卡片）。"""
    if not isinstance(task, dict) or task.get("kind") != "single":
        return False
    proj_path = ""
    try:
        st = _load_state()
        proj = _find_project(st, task.get("projectId") or "")
        proj_path = str(proj.get("path") or "")
    except Exception:
        proj_path = ""

    changed = False
    msgs = task.get("messages") or []
    inline_seen = set()
    last_ast_idx = -1
    for idx, m in enumerate(msgs):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        last_ast_idx = idx
        extracted = extract_artifacts_from_message(m, project_path=proj_path, limit=12)
        safe_arts: List[Dict[str, Any]] = []
        for a in extracted:
            ok_p, norm_p, _ = _validate_artifact_path(a.get("path") or "")
            if not ok_p:
                continue
            item = dict(a)
            item["path"] = norm_p
            if item.get("isImage"):
                item["url"] = "/api/hub/artifact-raw?path=" + urllib.parse.quote(norm_p, safe="")
            safe_arts.append(item)
            inline_seen.add(norm_p.lower())
        if safe_arts != (m.get("artifacts") or []):
            if safe_arts:
                m["artifacts"] = safe_arts
                changed = True
            elif m.get("artifacts"):
                m["artifacts"] = []
                changed = True

    # 将会话级 artifacts（如 Antigravity brain 目录文件）补充挂到最后一条 assistant 消息上
    if last_ast_idx >= 0 and (task.get("artifacts") or []):
        tail_msg = msgs[last_ast_idx]
        cur_list = list(tail_msg.get("artifacts") or [])
        for a in task.get("artifacts") or []:
            if not isinstance(a, dict) or not a.get("path"):
                continue
            ok_p, norm_p, _ = _validate_artifact_path(a["path"])
            if not ok_p or norm_p.lower() in inline_seen:
                continue
            if len(cur_list) >= 12:
                break
            ext = os.path.splitext(norm_p)[1].lower()
            item = {
                "name": a.get("name") or os.path.basename(norm_p),
                "path": norm_p,
                "kind": a.get("kind") or ext.lstrip(".") or "file",
                "size": int(a.get("size") or os.path.getsize(norm_p)),
                "isImage": ext in _IMAGE_EXTS,
            }
            if item["isImage"]:
                item["url"] = "/api/hub/artifact-raw?path=" + urllib.parse.quote(norm_p, safe="")
            cur_list.append(item)
            inline_seen.add(norm_p.lower())
        if cur_list != (tail_msg.get("artifacts") or []):
            tail_msg["artifacts"] = cur_list
            changed = True
    return changed


def read_artifact(path: str) -> Dict[str, Any]:
    ok_p, norm, err = _validate_artifact_path(path)
    if not ok_p:
        return {"ok": False, "error": err}
    try:
        sz = os.path.getsize(norm)
        ext = os.path.splitext(norm)[1].lower()
        if ext in _IMAGE_EXTS:
            url = "/api/hub/artifact-raw?path=" + urllib.parse.quote(norm, safe="")
            return {
                "ok": True,
                "isImage": True,
                "canOpen": True,
                "name": os.path.basename(norm),
                "path": norm,
                "size": sz,
                "url": url,
                "content": f"[图片文件] {os.path.basename(norm)} ({_fmt_size_kb(sz)})\n路径：{norm}",
            }
        with open(norm, "rb") as fb:
            head = fb.read(65536)
        if b"\x00" in head[:2048] or ext in (".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".pdf", ".zip", ".7z"):
            return {
                "ok": True,
                "isBinary": True,
                "canOpen": ext in _SAFE_OPEN_EXTS,
                "name": os.path.basename(norm),
                "path": norm,
                "size": sz,
                "content": f"[文件] {os.path.basename(norm)} ({_fmt_size_kb(sz)})\n路径：{norm}\n\n该格式不支持纯文本内联预览，可点击下方「定位文件」或「打开文件」查看。",
            }
        content = head.decode("utf-8", errors="replace")
        return {
            "ok": True,
            "canOpen": ext in _SAFE_OPEN_EXTS,
            "name": os.path.basename(norm),
            "path": norm,
            "size": sz,
            "truncated": sz > 65536,
            "content": content,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def get_artifact_raw(path: str) -> Dict[str, Any]:
    ok_p, norm, err = _validate_artifact_path(path)
    if not ok_p:
        return {"ok": False, "status": 403, "error": err}
    ext = os.path.splitext(norm)[1].lower()
    if ext not in _IMAGE_EXTS:
        return {"ok": False, "status": 403, "error": "仅允许直接加载图片产物"}
    mime = mimetypes.guess_type(norm)[0] or "application/octet-stream"
    return {"ok": True, "path": norm, "mime": mime, "name": os.path.basename(norm)}


def open_artifact_local(path: str, reveal: bool = True) -> Dict[str, Any]:
    ok_p, norm, err = _validate_artifact_path(path)
    if not ok_p:
        return {"ok": False, "error": err}
    if os.name != "nt":
        return {"ok": False, "error": "仅支持 Windows 本地打开/定位"}
    try:
        if reveal:
            import subprocess as _sp
            _sp.Popen(["explorer.exe", f"/select,{norm}"])
            return {"ok": True, "message": f"已在资源管理器定位：{os.path.basename(norm)}"}
        ext = os.path.splitext(norm)[1].lower()
        if ext not in _SAFE_OPEN_EXTS:
            return {"ok": False, "error": f"安全限制：不允许直接启动 {ext or '该类型'} 文件，请使用「定位文件」"}
        os.startfile(norm)
        return {"ok": True, "message": f"正在打开：{os.path.basename(norm)}"}
    except Exception as e:
        return {"ok": False, "error": f"打开失败：{e}"}
