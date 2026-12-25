#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
desktop_widget.py — 待办看板半透明桌面悬浮组件（Windows / pywebview）
===================================================================
特性：
  - 默认「贴在桌面底层」（alwaysOnTop=False），不遮挡日常工作窗口；支持一键切换置顶悬浮。
  - 支持自定义背景色、强调色、透明度（30%～100%），实时热更新（与工作台设置弹窗双向同步）。
  - 实时展示今日「上午 / 下午 / 晚上 / 下班后」（及今日未排时段）任务卡片。
  - 可直接在桌面组件内勾选完成或切换任务状态（未开始 / 进行中 / 已暂停 / 已完成），自动同步工作台与云端。
"""
import argparse
import ctypes
import json
import os
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(ROOT, "desktop_widget_config.json")
LOG_DIR = os.path.join(ROOT, "logs")
LOG_FILE = os.path.join(LOG_DIR, "desktop_widget.log")
PID_FILE = os.path.join(LOG_DIR, "desktop_widget.pid")
WINDOW_TITLE = "个人工作台 · 今日桌面组件"

DEFAULT_CONFIG = {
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

# Win32 constants
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
HWND_BOTTOM = 1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2
HTBOTTOMRIGHT = 17

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (ts, msg))
    except Exception:
        pass


def _load_cfg():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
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
    try:
        cfg["width"] = max(280, min(720, int(cfg.get("width") or 356)))
        cfg["height"] = max(320, min(1100, int(cfg.get("height") or 580)))
    except (TypeError, ValueError):
        cfg["width"], cfg["height"] = 356, 580
    return cfg


def _save_cfg(patch):
    cfg = _load_cfg()
    if isinstance(patch, dict):
        for k in DEFAULT_CONFIG:
            if k in patch:
                cfg[k] = patch[k]
    try:
        cfg["opacity"] = max(0.30, min(1.0, float(cfg.get("opacity", 0.86))))
    except (TypeError, ValueError):
        cfg["opacity"] = 0.86
    os.makedirs(ROOT, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)
    return cfg


def _write_pid():
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def _remove_pid():
    try:
        if os.path.exists(PID_FILE):
            with open(PID_FILE, "r", encoding="utf-8") as f:
                p = f.read().strip()
            if p == str(os.getpid()):
                os.remove(PID_FILE)
    except Exception:
        pass


def _get_screen_size():
    try:
        user32 = ctypes.windll.user32
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except Exception:
        return 1920, 1080


def _find_hwnd(window=None):
    try:
        if window is not None:
            native = getattr(window, "native", None)
            if native is not None and hasattr(native, "Handle"):
                return int(native.Handle.ToInt64())
    except Exception:
        pass
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE)
        if hwnd:
            return int(hwnd)
    except Exception:
        pass
    return 0


def _apply_win32_style(window, cfg, push_bottom=False):
    opacity = max(0.30, min(1.0, float(cfg.get("opacity", 0.86))))
    on_top = bool(cfg.get("alwaysOnTop", False))

    # WinForms native Opacity & TopMost (NEVER mutate ShowInTaskbar after handle creation:
    # it calls RecreateHandle() which destroys the initializing WebView2 child window!)
    try:
        native = getattr(window, "native", None)
        if native is not None:
            def _do_native():
                try:
                    native.Opacity = float(opacity)
                    native.TopMost = bool(on_top)
                except Exception as e:
                    _log("native style err: %s" % e)
            if hasattr(native, "InvokeRequired") and native.InvokeRequired:
                import System
                native.Invoke(System.Action(_do_native))
            else:
                _do_native()
    except Exception as e:
        _log("invoke native style err: %s" % e)

    hwnd = _find_hwnd(window)
    if not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_ex = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if new_ex != ex:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
        if on_top:
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        else:
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            if push_bottom:
                user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception as e:
        _log("win32 style err: %s" % e)


def _style_signature(cfg):
    return (
        str(cfg.get("bgColor") or "#f7f4ff").lower(),
        str(cfg.get("accentColor") or "#6a4ae8").lower(),
        round(float(cfg.get("opacity", 0.86)), 3),
        bool(cfg.get("alwaysOnTop", False)),
        bool(cfg.get("showDone", True)),
    )


def _apply_round_region(window, radius_px=14):
    hwnd = _find_hwnd(window)
    if not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        rect = (ctypes.c_long * 4)()
        if not user32.GetWindowRect(hwnd, rect):
            return
        w = int(rect[2] - rect[0])
        h = int(rect[3] - rect[1])
        if w <= 0 or h <= 0:
            return
        try:
            scale = user32.GetDpiForWindow(hwnd) / 96.0
        except Exception:
            scale = 1.0
        d = max(2, int(round(radius_px * 2 * scale)))
        rgn = gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, d, d)
        if not rgn:
            return
        ok = user32.SetWindowRgn(hwnd, rgn, True)
        if not ok:
            gdi32.DeleteObject(rgn)
            _log("SetWindowRgn failed hwnd=%s w=%s h=%s d=%s" % (hwnd, w, h, d))
    except Exception as e:
        _log("round_region err: %s" % e)


def _push_bottom_if_needed(window, cfg):
    if bool(cfg.get("alwaysOnTop", False)):
        return
    hwnd = _find_hwnd(window)
    if not hwnd:
        return
    try:
        ctypes.windll.user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    except Exception:
        pass


WIDGET_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>个人工作台 · 今日桌面组件</title>
<style>
  :root {
    --w-bg: #f7f4ff;
    --w-accent: #6a4ae8;
    --w-ink: #241d38;
    --w-muted: rgba(36,29,56,0.62);
    --w-line: rgba(36,29,56,0.12);
    --w-card: rgba(255,255,255,0.62);
    --w-card-hov: rgba(255,255,255,0.88);
    --w-ok: #159464;
    --w-mid: #b8791a;
    --w-hi: #d94353;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden;
    font-family: "HarmonyOS Sans SC","PingFang SC","Microsoft YaHei UI","Segoe UI",system-ui,sans-serif;
    background: var(--w-bg);
    color: var(--w-ink);
    user-select: none;
  }
  .shell {
    position: relative;
    width: 100%; height: 100%;
    display: flex; flex-direction: column;
    border: 1px solid var(--w-line);
    border-radius: 14px;
    background:
      radial-gradient(320px 180px at 0% 0%, color-mix(in srgb, var(--w-accent) 16%, transparent), transparent 65%),
      radial-gradient(280px 180px at 100% 100%, color-mix(in srgb, var(--w-accent) 10%, transparent), transparent 65%),
      var(--w-bg);
    overflow: hidden;
  }
  .head {
    flex: 0 0 auto;
    display: flex; align-items: center; gap: 7px;
    padding: 11px 12px 9px;
    border-bottom: 1px solid var(--w-line);
    cursor: grab;
  }
  .head:active { cursor: grabbing; }
  .h-grip {
    font-size: 13px; line-height: 1;
    color: var(--w-muted); opacity: .7;
    flex: none; letter-spacing: -1px;
  }
  .head:hover .h-grip { opacity: 1; color: var(--w-accent); }
  .resize-grip {
    position: absolute; right: 5px; bottom: 5px;
    width: 14px; height: 14px;
    cursor: nwse-resize; z-index: 10;
    background: linear-gradient(135deg, transparent 48%, var(--w-muted) 50%, var(--w-muted) 58%, transparent 60%, transparent 74%, var(--w-muted) 76%, var(--w-muted) 84%, transparent 86%);
    opacity: .55; border-radius: 0 0 10px 0;
  }
  .resize-grip:hover { opacity: 1; }
  .h-dot {
    width: 9px; height: 9px; border-radius: 50%;
    background: var(--w-accent);
    box-shadow: 0 0 8px var(--w-accent);
    flex: none;
  }
  .h-meta { flex: 1; min-width: 0; }
  .h-title { font-size: 13.5px; font-weight: 800; line-height: 1.2; }
  .h-sub { font-size: 11px; color: var(--w-muted); margin-top: 2px; font-variant-numeric: tabular-nums; }
  .h-btns { display: flex; align-items: center; gap: 4px; flex: none; -webkit-app-region: no-drag; }
  .ib {
    width: 24px; height: 24px; border-radius: 7px;
    border: 1px solid transparent; background: transparent;
    color: var(--w-muted); font-size: 12px; cursor: pointer;
    display: inline-grid; place-items: center; transition: .14s;
  }
  .ib:hover { background: var(--w-card-hov); color: var(--w-ink); border-color: var(--w-line); }
  .ib.on { background: color-mix(in srgb, var(--w-accent) 18%, transparent); color: var(--w-accent); border-color: color-mix(in srgb, var(--w-accent) 36%, transparent); }

  .style-pop {
    flex: 0 0 auto;
    display: none;
    padding: 10px 12px;
    border-bottom: 1px solid var(--w-line);
    background: var(--w-card);
    font-size: 11.5px;
    gap: 8px; flex-direction: column;
  }
  .style-pop.on { display: flex; }
  .sp-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
  .sp-lbl { font-weight: 700; color: var(--w-muted); min-width: 44px; }
  .swatches { display: flex; gap: 5px; align-items: center; }
  .sw {
    width: 18px; height: 18px; border-radius: 50%;
    border: 1.5px solid var(--w-line); cursor: pointer; padding: 0;
  }
  .sw.on { outline: 2px solid var(--w-accent); outline-offset: 1px; }
  .sp-row input[type="color"] { width: 22px; height: 20px; padding: 0; border: 1px solid var(--w-line); border-radius: 5px; background: transparent; cursor: pointer; }
  .sp-row input[type="range"] { flex: 1; accent-color: var(--w-accent); }
  .sp-val { min-width: 34px; text-align: right; font-variant-numeric: tabular-nums; font-weight: 700; }
  .sp-chk { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; color: var(--w-ink); }
  .sp-chk input { accent-color: var(--w-accent); }

  .body {
    flex: 1; min-height: 0; overflow-y: auto;
    padding: 10px 11px 12px;
    display: flex; flex-direction: column; gap: 9px;
  }
  .body::-webkit-scrollbar { width: 5px; }
  .body::-webkit-scrollbar-thumb { background: var(--w-line); border-radius: 9px; }

  .slot {
    border: 1px solid var(--w-line);
    border-radius: 10px;
    background: var(--w-card);
    padding: 8px 9px;
  }
  .slot-h {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 11.5px; font-weight: 800; margin-bottom: 6px;
  }
  .slot-h .left { display: flex; align-items: center; gap: 6px; }
  .slot-h .hint { font-size: 10.5px; font-weight: 500; color: var(--w-muted); }
  .slot-cnt {
    font-size: 10.5px; font-weight: 700; padding: 1px 6px; border-radius: 999px;
    background: color-mix(in srgb, var(--w-accent) 13%, transparent);
    color: var(--w-accent); font-variant-numeric: tabular-nums;
  }
  .slot-empty { font-size: 11px; color: var(--w-muted); padding: 2px 1px; opacity: .78; }

  .item {
    display: flex; align-items: flex-start; gap: 7px;
    padding: 5px 6px; border-radius: 7px; transition: .12s;
  }
  .item + .item { margin-top: 3px; }
  .item:hover { background: var(--w-card-hov); }
  .item.done .it-title { text-decoration: line-through; opacity: .55; }
  .chk {
    width: 15px; height: 15px; border-radius: 5px; flex: none; margin-top: 1px;
    border: 1.6px solid color-mix(in srgb, var(--w-accent) 60%, var(--w-line));
    background: transparent; cursor: pointer; display: inline-grid; place-items: center;
    font-size: 10px; font-weight: 900; color: #fff; padding: 0;
  }
  .item.done .chk { background: var(--w-ok); border-color: var(--w-ok); }
  .it-main { flex: 1; min-width: 0; }
  .it-title { font-size: 12.2px; font-weight: 600; line-height: 1.38; word-break: break-word; }
  .it-meta { display: flex; align-items: center; gap: 4px; margin-top: 2px; flex-wrap: wrap; }
  .pill { font-size: 9.8px; font-weight: 700; padding: 0.5px 5px; border-radius: 999px; }
  .pill.hi { background: rgba(217,67,83,.15); color: var(--w-hi); }
  .pill.per { background: color-mix(in srgb, var(--w-accent) 16%, transparent); color: var(--w-accent); }
  .pill.dur { background: var(--w-line); color: var(--w-muted); }

  .st-sel {
    flex: none;
    font-size: 10.5px; font-weight: 700;
    padding: 2px 4px; border-radius: 6px;
    border: 1px solid var(--w-line);
    background: transparent; color: var(--w-ink);
    cursor: pointer; outline: none; max-width: 68px;
  }
  .st-sel.doing { color: var(--w-accent); border-color: color-mix(in srgb, var(--w-accent) 42%, transparent); }
  .st-sel.paused { color: var(--w-mid); border-color: rgba(184,121,26,.42); }
  .st-sel.done { color: var(--w-ok); border-color: rgba(21,148,100,.42); }

  .foot {
    flex: 0 0 auto;
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 12px 8px;
    border-top: 1px solid var(--w-line);
    font-size: 10.5px; color: var(--w-muted);
    font-variant-numeric: tabular-nums;
  }
</style>
</head>
<body>
<div class="shell">
  <div class="head" id="dragHead" title="按住拖动窗口位置">
    <span class="h-grip" aria-hidden="true">⠿</span>
    <span class="h-dot"></span>
    <div class="h-meta">
      <div class="h-title">今日待办</div>
      <div class="h-sub" id="dateSub">加载中…</div>
    </div>
    <div class="h-btns">
      <button class="ib" id="pinBtn" title="切换贴桌面 / 置顶悬浮">📌</button>
      <button class="ib" id="styleBtn" title="调整颜色与透明度">🎨</button>
      <button class="ib" id="refreshBtn" title="立即刷新">↻</button>
      <button class="ib" id="closeBtn" title="关闭桌面组件">✕</button>
    </div>
  </div>

  <div class="style-pop" id="stylePop">
    <div class="sp-row">
      <span class="sp-lbl">底色</span>
      <div class="swatches" id="swatches">
        <button class="sw" data-bg="#f7f4ff" data-ac="#6a4ae8" style="background:#f7f4ff" title="浅粉紫"></button>
        <button class="sw" data-bg="#ffffff" data-ac="#6a4ae8" style="background:#ffffff" title="纯白"></button>
        <button class="sw" data-bg="#f4f1ea" data-ac="#b8791a" style="background:#f4f1ea" title="暖米纸"></button>
        <button class="sw" data-bg="#eef7f4" data-ac="#159464" style="background:#eef7f4" title="青雾绿"></button>
        <button class="sw" data-bg="#1f1b2e" data-ac="#9b7bf0" style="background:#1f1b2e" title="夜幕紫"></button>
        <button class="sw" data-bg="#12141c" data-ac="#38c8c0" style="background:#12141c" title="深空黑"></button>
      </div>
      <input type="color" id="bgPicker" title="自定义底色">
    </div>
    <div class="sp-row">
      <span class="sp-lbl">透明</span>
      <input type="range" id="opRange" min="30" max="100" step="1">
      <span class="sp-val" id="opVal">86%</span>
    </div>
    <div class="sp-row" style="justify-content:space-between">
      <label class="sp-chk"><input type="checkbox" id="showDoneChk"> 显示已完成</label>
      <span id="layerLabel" style="font-size:10.5px;color:var(--w-muted)">当前：贴桌面底层</span>
    </div>
  </div>

  <div class="body" id="slotList"></div>

  <div class="foot">
    <span id="statTxt">—</span>
    <span id="syncTxt">同步中…</span>
  </div>
  <div class="resize-grip" id="resizeGrip" title="拖动调整大小"></div>
</div>

<script>
(function(){
  const SLOT_DEFS = [
    {id:'morning',   name:'上午', hint:'09:00–12:00'},
    {id:'afternoon', name:'下午', hint:'13:30–18:00'},
    {id:'evening',   name:'晚上', hint:'19:00–21:30'},
    {id:'afterwork', name:'下班后', hint:'个人时间'},
    {id:'backlog',   name:'今日未排时段', hint:'待拖入时段', collapseEmpty:true}
  ];
  let cfg = {bgColor:'#f7f4ff', accentColor:'#6a4ae8', opacity:0.86, alwaysOnTop:false, showDone:true};
  let lastData = null;

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const $ = s => document.querySelector(s);

  function hexLum(hex){
    const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || '').trim());
    if(!m) return 0.9;
    const n = parseInt(m[1], 16);
    const r = ((n >> 16) & 255) / 255;
    const g = ((n >> 8) & 255) / 255;
    const b = (n & 255) / 255;
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }

  function applyTheme(c){
    cfg = Object.assign({}, cfg, c || {});
    const isDark = hexLum(cfg.bgColor) < 0.42;
    const rs = document.documentElement.style;
    rs.setProperty('--w-bg', cfg.bgColor || '#f7f4ff');
    rs.setProperty('--w-accent', cfg.accentColor || '#6a4ae8');
    rs.setProperty('--w-ink', isDark ? '#f2eefc' : '#241d38');
    rs.setProperty('--w-muted', isDark ? 'rgba(242,238,252,0.62)' : 'rgba(36,29,56,0.60)');
    rs.setProperty('--w-line', isDark ? 'rgba(255,255,255,0.12)' : 'rgba(36,29,56,0.12)');
    rs.setProperty('--w-card', isDark ? 'rgba(255,255,255,0.06)' : 'rgba(255,255,255,0.60)');
    rs.setProperty('--w-card-hov', isDark ? 'rgba(255,255,255,0.12)' : 'rgba(255,255,255,0.88)');
    rs.setProperty('--w-ok', isDark ? '#36c78f' : '#159464');
    rs.setProperty('--w-mid', isDark ? '#f0b254' : '#b8791a');
    rs.setProperty('--w-hi', isDark ? '#ff6b7a' : '#d94353');

    $('#bgPicker').value = /^#[0-9a-f]{6}$/i.test(cfg.bgColor) ? cfg.bgColor : '#f7f4ff';
    const pct = Math.round((cfg.opacity || 0.86) * 100);
    $('#opRange').value = pct;
    $('#opVal').textContent = pct + '%';
    $('#showDoneChk').checked = cfg.showDone !== false;
    $('#pinBtn').classList.toggle('on', !!cfg.alwaysOnTop);
    $('#pinBtn').title = cfg.alwaysOnTop ? '当前：始终置顶（点击切换贴桌面）' : '当前：贴桌面底层（点击切换置顶）';
    $('#layerLabel').textContent = cfg.alwaysOnTop ? '当前：始终置顶悬浮' : '当前：贴桌面底层';
    document.querySelectorAll('.sw').forEach(el => {
      el.classList.toggle('on', el.dataset.bg.toLowerCase() === String(cfg.bgColor || '').toLowerCase());
    });
    if(lastData) renderData(lastData);
  }
  window.__applyWidgetConfig = applyTheme;

  function renderData(d){
    lastData = d;
    if(!d || !d.ok){
      $('#slotList').innerHTML = '<div class="slot"><div class="slot-empty">' + esc((d && d.error) || '暂时无法连接到工作台服务') + '</div></div>';
      $('#syncTxt').textContent = '未连接';
      return;
    }
    $('#dateSub').textContent = d.dateLabel || '';
    const groups = d.slots || {};
    let total = 0, doneCnt = 0;

    const html = SLOT_DEFS.map(def => {
      const raw = groups[def.id] || [];
      const visible = cfg.showDone === false ? raw.filter(x => x.status !== 'done') : raw;
      raw.forEach(x => { total++; if(x.status === 'done') doneCnt++; });
      if(def.collapseEmpty && !visible.length) return '';
      return '<div class="slot">' +
        '<div class="slot-h"><span class="left">' + def.name + ' <span class="hint">' + def.hint + '</span></span>' +
        '<span class="slot-cnt">' + visible.length + '</span></div>' +
        (visible.length ? visible.map(it => {
          const isDone = it.status === 'done';
          const badges = [];
          if(it.prio === 'hi') badges.push('<span class="pill hi">高</span>');
          if(it.tag === 'personal') badges.push('<span class="pill per">个人</span>');
          if(it.dur) badges.push('<span class="pill dur">' + esc(it.dur) + '</span>');
          return '<div class="item' + (isDone ? ' done' : '') + '">' +
            '<button class="chk" data-id="' + esc(it.id) + '" data-done="' + (isDone ? '1' : '0') + '">' + (isDone ? '✓' : '') + '</button>' +
            '<div class="it-main">' +
              '<div class="it-title">' + esc(it.title || '未命名任务') + '</div>' +
              (badges.length ? '<div class="it-meta">' + badges.join('') + '</div>' : '') +
            '</div>' +
            '<select class="st-sel ' + esc(it.status) + '" data-id="' + esc(it.id) + '">' +
              '<option value="todo"' + (it.status === 'todo' ? ' selected' : '') + '>未开始</option>' +
              '<option value="doing"' + (it.status === 'doing' ? ' selected' : '') + '>进行中</option>' +
              '<option value="paused"' + (it.status === 'paused' ? ' selected' : '') + '>已暂停</option>' +
              '<option value="done"' + (it.status === 'done' ? ' selected' : '') + '>已完成</option>' +
            '</select>' +
          '</div>';
        }).join('') : '<div class="slot-empty">暂无安排</div>') +
      '</div>';
    }).join('');

    $('#slotList').innerHTML = html || '<div class="slot"><div class="slot-empty">今天还没有任务安排</div></div>';
    $('#statTxt').textContent = '已完成 ' + doneCnt + ' / 共 ' + total;
    $('#syncTxt').textContent = '更新 ' + (d.syncedAt || '');
  }

  async function refresh(){
    if(!window.pywebview || !window.pywebview.api) return;
    try{
      const d = await window.pywebview.api.get_today();
      renderData(d);
    }catch(e){}
  }

  async function setStatus(id, st){
    if(!window.pywebview || !window.pywebview.api) return;
    $('#syncTxt').textContent = '保存中…';
    try{
      const d = await window.pywebview.api.set_card_status(id, st);
      renderData(d);
    }catch(e){
      $('#syncTxt').textContent = '保存失败';
    }
  }

  async function pushStyle(patch){
    applyTheme(patch);
    if(window.pywebview && window.pywebview.api){
      try{ await window.pywebview.api.update_style(patch); }catch(e){}
    }
  }

  $('#slotList').addEventListener('click', e => {
    const chk = e.target.closest('.chk');
    if(!chk) return;
    const isDone = chk.dataset.done === '1';
    setStatus(chk.dataset.id, isDone ? 'todo' : 'done');
  });
  $('#slotList').addEventListener('change', e => {
    const sel = e.target.closest('.st-sel');
    if(!sel) return;
    setStatus(sel.dataset.id, sel.value);
  });

  $('#styleBtn').addEventListener('click', () => {
    $('#stylePop').classList.toggle('on');
    $('#styleBtn').classList.toggle('on', $('#stylePop').classList.contains('on'));
  });
  $('#pinBtn').addEventListener('click', () => pushStyle({alwaysOnTop: !cfg.alwaysOnTop}));
  $('#refreshBtn').addEventListener('click', refresh);
  $('#closeBtn').addEventListener('click', () => {
    if(window.pywebview && window.pywebview.api) window.pywebview.api.close_widget();
  });
  $('#swatches').addEventListener('click', e => {
    const b = e.target.closest('.sw');
    if(!b) return;
    pushStyle({bgColor: b.dataset.bg, accentColor: b.dataset.ac});
  });
  $('#bgPicker').addEventListener('input', e => pushStyle({bgColor: e.target.value}));
  $('#opRange').addEventListener('input', e => {
    const v = parseInt(e.target.value, 10) / 100;
    $('#opVal').textContent = e.target.value + '%';
    pushStyle({opacity: v});
  });
  $('#showDoneChk').addEventListener('change', e => pushStyle({showDone: e.target.checked}));

  $('#dragHead').addEventListener('mousedown', e => {
    if(e.button !== 0) return;
    if(e.target.closest('.h-btns, button, input, select')) return;
    e.preventDefault();
    if(window.pywebview && window.pywebview.api && window.pywebview.api.start_drag){
      window.pywebview.api.start_drag();
    }
  });
  $('#resizeGrip').addEventListener('mousedown', e => {
    if(e.button !== 0) return;
    e.preventDefault();
    if(window.pywebview && window.pywebview.api && window.pywebview.api.start_resize){
      window.pywebview.api.start_resize();
    }
  });

  let booted = false;
  function boot(){
    if(booted) return;
    if(window.pywebview && window.pywebview.api){
      booted = true;
      window.pywebview.api.get_config().then(c => applyTheme(c)).catch(() => {});
      refresh();
      setInterval(refresh, 6000);
    } else {
      setTimeout(boot, 120);
    }
  }
  window.addEventListener('pywebviewready', boot);
  setTimeout(boot, 350);
})();
</script>
</body>
</html>
"""


class WidgetApi:
    def __init__(self, server_url, window_holder):
        self.server_url = server_url.rstrip("/")
        self.window_holder = window_holder

    def get_config(self):
        return _load_cfg()

    def get_today(self):
        try:
            req = urllib.request.Request(self.server_url + "/api/widget/today", method="GET")
            with LOCAL_OPENER.open(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as e:
            return {"ok": False, "error": "连接工作台失败：%s" % str(e)[:80]}

    def set_card_status(self, card_id, status):
        try:
            body = json.dumps({"id": card_id, "status": status}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                self.server_url + "/api/widget/card-status",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with LOCAL_OPENER.open(req, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as e:
            return {"ok": False, "error": "更新状态失败：%s" % str(e)[:80]}

    def _nc_hit(self, hit_code):
        win = self.window_holder.get("win")
        if win is None:
            return False
        hwnd = _find_hwnd(win)
        if not hwnd:
            return False
        def _send():
            try:
                user32 = ctypes.windll.user32
                user32.ReleaseCapture()
                user32.PostMessageW(hwnd, WM_NCLBUTTONDOWN, hit_code, 0)
            except Exception as e:
                _log("nc_hit(%s) err: %s" % (hit_code, e))
        try:
            native = getattr(win, "native", None)
            if native is not None and hasattr(native, "InvokeRequired") and native.InvokeRequired:
                import System
                native.Invoke(System.Action(_send))
            else:
                _send()
            return True
        except Exception as e:
            _log("nc_hit invoke err: %s" % e)
            return False

    def start_drag(self):
        return self._nc_hit(HTCAPTION)

    def start_resize(self):
        return self._nc_hit(HTBOTTOMRIGHT)

    def update_style(self, patch):
        prev_cfg = _load_cfg()
        prev_top = bool(prev_cfg.get("alwaysOnTop", False))
        cfg = _save_cfg(patch)
        new_top = bool(cfg.get("alwaysOnTop", False))
        win = self.window_holder.get("win")
        if win is not None:
            _apply_win32_style(win, cfg, push_bottom=(prev_top and not new_top))
        return cfg

    def close_widget(self):
        win = self.window_holder.get("win")
        _save_bounds(win, enabled_override=False)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        return True


def _save_bounds(window, enabled_override=None):
    patch = {}
    if enabled_override is not None:
        patch["enabled"] = bool(enabled_override)
    if window is not None:
        try:
            x, y = int(window.x), int(window.y)
            w, h = int(window.width), int(window.height)
            if w >= 260 and h >= 280 and -2000 < x < 10000 and -2000 < y < 10000:
                patch.update({"x": x, "y": y, "width": w, "height": h})
        except Exception:
            pass
    if patch:
        _save_cfg(patch)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-url", default="http://127.0.0.1:8088")
    args = parser.parse_args()

    import webview

    _write_pid()
    cfg = _load_cfg()
    sw, sh = _get_screen_size()
    w = cfg["width"]
    h = cfg["height"]
    x = cfg["x"] if cfg.get("x") is not None else max(20, sw - w - 24)
    y = cfg["y"] if cfg.get("y") is not None else 52
    x = max(0, min(max(0, sw - 120), int(x)))
    y = max(0, min(max(0, sh - 120), int(y)))

    holder = {"win": None, "stop": False, "save_timer": None}
    api = WidgetApi(args.server_url, holder)

    win = webview.create_window(
        WINDOW_TITLE,
        html=WIDGET_HTML,
        js_api=api,
        width=w,
        height=h,
        x=int(x),
        y=int(y),
        resizable=True,
        frameless=True,
        shadow=False,
        easy_drag=False,
        on_top=bool(cfg.get("alwaysOnTop")),
        background_color=cfg.get("bgColor") or "#f7f4ff",
    )
    holder["win"] = win

    def _schedule_save_bounds(*_args):
        if holder["stop"]:
            return
        t = holder.get("save_timer")
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        timer = threading.Timer(0.45, lambda: _save_bounds(win))
        timer.daemon = True
        holder["save_timer"] = timer
        timer.start()

    def _on_loaded():
        cur_cfg = _load_cfg()
        _apply_win32_style(win, cur_cfg, push_bottom=True)
        _apply_round_region(win)
        try:
            win.evaluate_js("window.__applyWidgetConfig && window.__applyWidgetConfig(%s)" % json.dumps(cur_cfg, ensure_ascii=False))
        except Exception as e:
            _log("on_loaded eval err: %s" % e)
        _log("widget loaded hwnd=%s x=%s y=%s" % (_find_hwnd(win), x, y))

    def _on_resized(*_args):
        _apply_round_region(win)
        _schedule_save_bounds()

    def _on_closing():
        holder["stop"] = True
        t = holder.get("save_timer")
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        _save_bounds(win)

    win.events.loaded += _on_loaded
    win.events.moved += _schedule_save_bounds
    win.events.resized += _on_resized
    win.events.closing += _on_closing

    def _watch_config():
        last_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
        last_style = _style_signature(_load_cfg())
        while not holder["stop"]:
            time.sleep(1.0)
            try:
                if os.path.exists(CONFIG_FILE):
                    mt = os.path.getmtime(CONFIG_FILE)
                    if mt != last_mtime:
                        last_mtime = mt
                        new_cfg = _load_cfg()
                        if not new_cfg.get("enabled", True):
                            try:
                                win.destroy()
                            except Exception:
                                pass
                            break
                        new_style = _style_signature(new_cfg)
                        if new_style != last_style:
                            prev_top = last_style[3]
                            last_style = new_style
                            new_top = new_style[3]
                            _apply_win32_style(win, new_cfg, push_bottom=(prev_top and not new_top))
                            try:
                                win.evaluate_js("window.__applyWidgetConfig && window.__applyWidgetConfig(%s)" % json.dumps(new_cfg, ensure_ascii=False))
                            except Exception:
                                pass
            except Exception as e:
                _log("watch_config err: %s" % e)

    threading.Thread(target=_watch_config, daemon=True).start()

    try:
        webview.start(debug=False)
    except Exception as e:
        _log("webview.start fatal: %s" % e)
        raise
    finally:
        holder["stop"] = True
        _remove_pid()


if __name__ == "__main__":
    main()
