#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ai_service.py — 全局共享 AI 连接与调用引擎（纯主干通用版）
========================================================
职责：
  - 统一管理工作台所有模块共享的 AI 模型配置（global_ai_config.json）。
  - 支持 OpenAI 兼容 / Anthropic / Gemini 多协议、内网代理自动绕过、推理模型 max_tokens 自动重试。
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(ROOT, "global_ai_config.json")

SHARED_KEYS = (
    "provider",
    "apiBase",
    "apiKey",
    "model",
    "visionEnabled",
    "temperature",
    "maxTokens",
    "timeoutSec",
    "useProxy",
)

DEFAULT_CONFIG = {
    "provider": "openai",
    "apiBase": "https://api.openai.com/v1",
    "apiKey": "",
    "model": "gpt-4o-mini",
    "visionEnabled": True,
    "temperature": 0.2,
    "maxTokens": 8192,
    "timeoutSec": 90,
    "useProxy": True,
}

_LOCK = threading.Lock()


def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _mask_key(k):
    s = str(k or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "****" + s[-4:]


def _sanitize_cfg(raw, base=None):
    merged = dict(base or DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return merged

    if raw.get("provider") in ("openai", "anthropic", "gemini"):
        merged["provider"] = raw["provider"]
    for sk in ("apiBase", "model"):
        if sk in raw and raw[sk] is not None:
            merged[sk] = str(raw[sk]).strip()
    for bk in ("visionEnabled", "useProxy"):
        if bk in raw:
            merged[bk] = bool(raw[bk])
    for ik, lo, hi, fb in (
        ("maxTokens", 256, 32000, 8192),
        ("timeoutSec", 10, 300, 90),
    ):
        if ik in raw and raw[ik] is not None:
            try:
                merged[ik] = max(lo, min(hi, int(raw[ik])))
            except (TypeError, ValueError):
                merged[ik] = fb
    if "temperature" in raw and raw["temperature"] is not None:
        try:
            merged["temperature"] = max(0.0, min(2.0, float(raw["temperature"])))
        except (TypeError, ValueError):
            pass

    if raw.get("clearApiKey") is True:
        merged["apiKey"] = ""
    elif raw.get("apiKey") is not None and str(raw["apiKey"]).strip():
        merged["apiKey"] = str(raw["apiKey"]).strip()
    return merged


def get_config(mask_secret=True):
    with _LOCK:
        raw = _load_json(CONFIG_FILE, {})
        cfg = dict(DEFAULT_CONFIG)
        if isinstance(raw, dict):
            for k in SHARED_KEYS:
                if k in raw and raw[k] is not None:
                    cfg[k] = raw[k]
        if not mask_secret:
            return cfg
        out = dict(cfg)
        ak = str(cfg.get("apiKey") or "").strip()
        out["apiKeySet"] = bool(ak)
        out["apiKeyMasked"] = _mask_key(ak)
        out["apiKey"] = ""
        out["configured"] = bool(ak and (cfg.get("apiBase") or "").strip() and (cfg.get("model") or "").strip())
        return out


def is_configured():
    cfg = get_config(mask_secret=False)
    return bool((cfg.get("apiKey") or "").strip() and (cfg.get("apiBase") or "").strip() and (cfg.get("model") or "").strip())


def save_config(patch):
    if not isinstance(patch, dict):
        return {"ok": False, "error": "无效的 AI 配置数据"}
    with _LOCK:
        cur = _load_json(CONFIG_FILE, {})
        base = dict(DEFAULT_CONFIG)
        if isinstance(cur, dict):
            for k in SHARED_KEYS:
                if k in cur and cur[k] is not None:
                    base[k] = cur[k]
        merged = _sanitize_cfg(patch, base=base)
        _atomic_write_json(CONFIG_FILE, merged)
    return {"ok": True, "config": get_config(mask_secret=True)}


def should_use_proxy(url, use_proxy):
    if not use_proxy:
        return False
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if (
            host in ("localhost", "127.0.0.1", "::1")
            or host.endswith(".local")
            or host.startswith(("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31."))
        ):
            return False
    except Exception:
        pass
    return True


def _make_opener(use_proxy=False):
    if use_proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_post_json(url, headers, payload, timeout=90, use_proxy=True):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    opener = _make_opener(use_proxy=should_use_proxy(url, use_proxy))
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        raise RuntimeError("HTTP %s：%s" % (e.code, raw[:500]))


def call_ai(cfg, system_prompt, user_text, vision_images=None, max_tokens_override=None, temperature_override=None):
    if not cfg:
        cfg = get_config(mask_secret=False)
    provider = (cfg.get("provider") or "openai").lower()
    api_base = (cfg.get("apiBase") or "").strip().rstrip("/")
    api_key = (cfg.get("apiKey") or "").strip()
    model = (cfg.get("model") or "").strip()
    temperature = float(
        temperature_override if temperature_override is not None
        else (cfg.get("temperature") if cfg.get("temperature") is not None else 0.2)
    )
    max_tokens = int(max_tokens_override if max_tokens_override is not None else (cfg.get("maxTokens") or 8192))
    timeout = float(cfg.get("timeoutSec") or 90)
    use_proxy = bool(cfg.get("useProxy", True))
    imgs = vision_images or []

    if not api_base or not api_key or not model:
        raise RuntimeError("全局 AI 接口未配置完整（请检查接口地址、API Key 与模型名称）")

    if provider == "anthropic":
        url = api_base if api_base.endswith("/messages") else (
            (api_base + "/messages") if api_base.endswith("/v1") else (api_base + "/v1/messages")
        )
        content = []
        for im in imgs:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": im["mime"], "data": im["b64"]},
            })
        content.append({"type": "text", "text": user_text})
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": content}],
        }
        _, res = _http_post_json(url, headers, payload, timeout=timeout, use_proxy=use_proxy)
        parts = [b.get("text", "") for b in (res.get("content") or []) if b.get("type") == "text"]
        out = "\n".join(parts).strip()
        if not out:
            raise RuntimeError("Anthropic 返回内容为空")
        return out

    if provider == "gemini":
        base = api_base
        if not base.endswith("/v1beta") and not base.endswith("/v1"):
            base = base + "/v1beta"
        url = "%s/models/%s:generateContent?key=%s" % (
            base, urllib.parse.quote(model, safe=""), urllib.parse.quote(api_key, safe="")
        )
        parts = [{"text": user_text}]
        for im in imgs:
            parts.append({"inline_data": {"mime_type": im["mime"], "data": im["b64"]}})
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        _, res = _http_post_json(url, headers, payload, timeout=timeout, use_proxy=use_proxy)
        cands = res.get("candidates") or []
        txt_parts = []
        if cands:
            for p in ((cands[0].get("content") or {}).get("parts") or []):
                if p.get("text"):
                    txt_parts.append(p["text"])
        out = "\n".join(txt_parts).strip()
        if not out:
            raise RuntimeError("Gemini 返回内容为空")
        return out

    url = api_base if api_base.endswith("/chat/completions") else (api_base + "/chat/completions")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer %s" % api_key,
        "Accept": "application/json",
    }

    def _build_user_content(txt):
        if not imgs:
            return txt
        arr = [{"type": "text", "text": txt}]
        for im in imgs:
            arr.append({
                "type": "image_url",
                "image_url": {"url": "data:%s;base64,%s" % (im["mime"], im["b64"])},
            })
        return arr

    def _do_openai(tok_limit, txt_prompt):
        payload = {
            "model": model,
            "temperature": temperature,
            "max_tokens": tok_limit,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": _build_user_content(txt_prompt)},
            ],
        }
        _, res = _http_post_json(url, headers, payload, timeout=timeout, use_proxy=use_proxy)
        choices = res.get("choices") or []
        if not choices:
            raise RuntimeError("AI 接口未返回 choices：%s" % json.dumps(res, ensure_ascii=False)[:300])
        c0 = choices[0]
        msg = c0.get("message") or {}
        txt = msg.get("content")
        if isinstance(txt, list):
            txt = "\n".join(x.get("text", "") for x in txt if isinstance(x, dict))
        txt = str(txt or "").strip()
        return txt, c0.get("finish_reason") or "", str(msg.get("reasoning_content") or ""), res.get("usage") or {}

    out, finish_reason, reasoning, usage = _do_openai(max_tokens, user_text)
    if not out and (finish_reason == "length" or reasoning):
        retry_tokens = min(16384, max(int(max_tokens) * 2, 8192))
        hint = "\n\n（请简短思考，直接输出精简的中文最终结果，不要把字数耗在思考过程里。）"
        out, finish_reason, reasoning, usage = _do_openai(retry_tokens, user_text + hint)

    if not out:
        if finish_reason == "length" or reasoning:
            ctok = (usage.get("completion_tokens") if isinstance(usage, dict) else None) or max_tokens
            raise RuntimeError(
                "推理模型在思考阶段耗尽了 max_tokens（%s tokens），未及输出正文；请在「全局 AI 设置」调大最大输出 Token 或更换非思考模型"
                % ctok
            )
        raise RuntimeError("AI 返回文本为空（finish_reason=%s）" % (finish_reason or "unknown"))
    return out


def test_ai_connection(override_cfg=None):
    saved = get_config(mask_secret=False)
    cfg = dict(saved)
    if isinstance(override_cfg, dict):
        for k in ("provider", "apiBase", "model", "useProxy", "timeoutSec", "temperature"):
            if k in override_cfg and override_cfg[k] is not None:
                cfg[k] = override_cfg[k]
        if override_cfg.get("apiKey") and str(override_cfg.get("apiKey")).strip():
            cfg["apiKey"] = str(override_cfg.get("apiKey")).strip()
    cfg["maxTokens"] = 2048
    cfg["timeoutSec"] = min(30, int(cfg.get("timeoutSec") or 30))

    t0 = time.time()
    try:
        reply = call_ai(cfg, "你是一个连通性测试助手。", "请只回复：连接正常", vision_images=None)
        ms = int((time.time() - t0) * 1000)
        return {"ok": True, "latencyMs": ms, "model": cfg.get("model"), "reply": reply[:200]}
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return {"ok": False, "latencyMs": ms, "model": cfg.get("model"), "error": str(e)}
