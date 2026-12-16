/* 跨端同步桥 v2 —— 由服务端注入，不修改 工作台.html 本身
 *
 * 防数据丢失的三道闸：
 *  1. 启动拉取失败 → 全程只读，绝不推送（旧快照再也推不上去）
 *  2. 每次推送带 baseRev，服务端校验不通过则 409，由人决定保留哪一边
 *  3. 服务端另有"空库/骤降"保护与写前快照兜底
 */
(function () {
  'use strict';

  var KEY = 'wb_v2', REVK = 'wb_sync_rev', HASHK = 'wb_sync_hash';
  if (location.protocol === 'file:') return;

  var _set = Storage.prototype.setItem;

  /* 分享链接可能带 ?sharecode=，所有接口都要带上它才能通过网关校验 */
  function api(p, extra) {
    var q = window.__WBQ || '';
    if (extra) q += (q ? '&' : '?') + extra;
    return p + q;
  }

  var baseRev = 0, baseHash = '';
  try {
    baseRev = parseInt(localStorage.getItem(REVK) || '0', 10) || 0;
    baseHash = localStorage.getItem(HASHK) || '';
  } catch (e) {}

  var clientId = (function () {
    var k = 'wb_sync_client';
    try {
      var v = localStorage.getItem(k);
      if (!v) { v = Math.random().toString(36).slice(2, 8); _set.call(localStorage, k, v); }
      return v;
    } catch (e) { return 'na'; }
  })();

  var bootOk = false;      // 是否成功连上云端（决定敢不敢推）
  var lastRaw = '';        // 与云端一致的快照
  var dirty = false;       // 有未推送的本地改动
  var pushing = false;
  var retry = false;
  var forceOnce = false;
  var clearIntentOnce = false;   // 下一次推送是「一键清空卡片」，放行服务端空库闸
  var userTouched = false; // 用户是否真的动过（区分"程序初始化写入"与"人的编辑"）
  var timer = null, lastAct = Date.now();

  /* ---------- 同步 XHR（启动阶段必须阻塞） ---------- */
  function syncXhr(method, url, body) {
    try {
      var x = new XMLHttpRequest();
      x.open(method, url, false);
      if (body) x.setRequestHeader('Content-Type', 'application/json');
      x.send(body || null);
      if (x.status < 200 || x.status >= 300) return null;
      return JSON.parse(x.responseText);
    } catch (e) { return null; }
  }

  /* ---------- 1. 启动前拉取云端 ----------
     铁律：云端是唯一真相源。本机任何时候都不在启动阶段主动推送本地数据。
     （历史事故：本机 rev 比云端大时曾自动 dirty→push，把旧整库顶掉新数据） */
  function adoptRemote(b) {
    try {
      _set.call(localStorage, KEY, JSON.stringify(b.data));
      _set.call(localStorage, REVK, String(b.rev));
      baseRev = b.rev;
      baseHash = b.hash || '';
      _set.call(localStorage, HASHK, baseHash);
    } catch (e) {}
  }
  /* 本机数据与云端不同又不敢确定谁对时，先留一份可找回的副本 */
  function keepOrphan(tag) {
    try {
      var raw = localStorage.getItem(KEY);
      if (!raw) return;
      _set.call(localStorage, 'wb_orphan_' + tag + '_' + Date.now(), raw);
    } catch (e) {}
  }

  var boot = syncXhr('GET', api('/api/state', 't=' + Date.now()));
  if (boot && typeof boot.rev === 'number') {
    bootOk = true;
    var bootHash = boot.hash || '';
    if (boot.rev > baseRev) {
      /* 云端更新 → 无条件以云端为准（本地只是缓存） */
      adoptRemote(boot);
    } else if (boot.rev === baseRev) {
      /* 版本相同但内容指纹不同 = 发生过分叉，以云端为准，本地留副本 */
      if (baseHash && bootHash && baseHash !== bootHash) {
        console.warn('[wb-sync] 同版本内容不一致，采用云端，本机副本已留存');
        keepOrphan('fork');
        adoptRemote(boot);
      }
    } else {
      /* 云端 rev 比本机小：服务端可能被重置或数据被回滚。
         绝不再自动推送（这正是上次数据被抹掉的原因），改为以云端为准 + 留存本机副本。 */
      console.warn('[wb-sync] 云端版本(' + boot.rev + ')小于本机(' + baseRev + ')，采用云端，本机副本已留存');
      keepOrphan('older');
      adoptRemote(boot);
    }
    try { lastRaw = localStorage.getItem(KEY) || ''; } catch (e) {}
  }
  if (!bootOk) console.warn('[wb-sync] 启动拉取失败：进入只读模式，本次不上传任何数据');

  /* ---------- 2. 劫持写入 ---------- */
  Storage.prototype.setItem = function (k, v) {
    var r = _set.apply(this, arguments);
    if (k === KEY) {
      try {
        if (String(v) !== lastRaw && !window.__wbApplying) {
          dirty = true;
          clearTimeout(timer);
          timer = setTimeout(push, 700);
        }
      } catch (e) {}
    }
    return r;
  };

  /* ---------- 推送 ---------- */
  function push() {
    if (!bootOk) { setState('readonly'); return; }   // ← 第一道闸
    if (panelOpen) return;
    if (pushing) { retry = true; return; }
    var raw;
    try { raw = localStorage.getItem(KEY); } catch (e) { return; }
    if (!raw || raw === lastRaw) { dirty = false; setState('ok'); return; }
    var data;
    try { data = JSON.parse(raw); } catch (e) { return; }

    pushing = true; setState('syncing');
    var force = forceOnce; forceOnce = false;
    var clearIntent = clearIntentOnce; clearIntentOnce = false;

    fetch(api('/api/state'), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data: data, baseRev: baseRev, baseHash: baseHash,
                             client: clientId, force: force, clearIntent: clearIntent })
    }).then(function (r) {
      return r.json().then(function (j) { return { status: r.status, body: j }; });
    }).then(function (res) {
      pushing = false;
      var body = res.body || {};

      if (res.status === 200 && typeof body.rev === 'number') {
        baseRev = body.rev;
        baseHash = body.hash || '';
        _set.call(localStorage, REVK, String(body.rev));
        _set.call(localStorage, HASHK, baseHash);
        var now;
        try { now = localStorage.getItem(KEY) || raw; } catch (e) { now = raw; }
        lastRaw = raw;
        dirty = (now !== raw);
        setState('ok');
        if (retry) { retry = false; push(); }
        return;
      }

      if (res.status === 409 && body.error === 'stale') { onStale(body); return; }
      if (res.status === 409 && body.error === 'guard') { onGuard(body); return; }

      setState('off');
    }).catch(function () {
      pushing = false;
      setState('off');
    });
  }


  var LISTS = ['cards', 'notes', 'links', 'countdowns', 'mistakes'];

  /* 纯增量合并：只有当"双方共有的记录内容完全一致"时才合并（即双方只是各自新增）
   * 合并结果取并集 —— 宁可多留一条，不可误删一条；同一条记录两端都改过则放弃，交给用户 */
  function tryMerge(serverData) {
    if (!serverData) return null;
    var local;
    try { local = JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) { return null; }
    if (!local) return null;

    var out = JSON.parse(JSON.stringify(serverData));
    var changed = false;

    for (var i = 0; i < LISTS.length; i++) {
      var k = LISTS[i];
      var sList = serverData[k] || [], lList = local[k] || [];
      var sMap = {}, lMap = {};
      for (var a = 0; a < sList.length; a++) {
        var it = sList[a];
        if (!it || !it.id) { sMap = null; break; }
        sMap[it.id] = it;
      }
      for (var b = 0; b < lList.length; b++) {
        var jt = lList[b];
        if (!jt || !jt.id) { lMap = null; break; }
        lMap[jt.id] = jt;
      }
      if (sMap === null || lMap === null) return null;   // 有匿名记录，无法判定，放弃

      for (var id in sMap) {
        if (!lMap[id]) continue;
        if (JSON.stringify(lMap[id]) !== JSON.stringify(sMap[id])) return null;  // 同一条两边都改了
      }

      var merged = sList.slice();
      for (var c = 0; c < lList.length; c++) {
        if (!sMap[lList[c].id]) { merged.push(lList[c]); changed = true; }
      }
      out[k] = merged;
    }

    if (!changed) return null;
    // 视图类偏好（主题/视图/搜索词/折叠状态）以本机为准
    ['v', 'theme', 'view', 'q', 'hideDone', 'fold'].forEach(function (key) {
      if (key in local) out[key] = local[key];
    });
    return out;
  }

  /* 冲突时先尝试自动合并，合并成功就静默继续；真冲突才让用户选 */
  function resolveStale(body) {
    // 落后超过 2 个版本 → 这是"睡醒的旧设备"，不是并发编辑，不合并且不自动覆盖
    if (body.rev - baseRev > 2) {
      console.info('[wb-sync] 本机落后 ' + (body.rev - baseRev) + ' 个版本，判定为陈旧快照，交由用户决定');
      return false;
    }
    var merged = tryMerge(body.data);
    if (!merged) return false;
    console.info('[wb-sync] 检测到纯增量差异，已自动合并（云端 rev ' + body.rev + '）');
    window.__wbApplying = true;
    try { _set.call(localStorage, KEY, JSON.stringify(merged)); } catch (e) {}
    window.__wbApplying = false;
    baseRev = body.rev;
    baseHash = body.hash || '';
    try { _set.call(localStorage, HASHK, baseHash); } catch (e) {}
    lastRaw = JSON.stringify(body.data);
    dirty = true;
    push();
    return true;
  }

  /* 云端已被别处更新：能自动合并就合并，否则交给人选 */
  function onStale(body) {
    setState('off');
    if (!userTouched && !dirty) { applyRemote(body.rev, body.data, null, body.hash); return; }
    if (resolveStale(body)) return;
    showPanel({
      title: '云端已被其他设备更新',
      desc: '本机还停留在旧版本（云端 rev ' + body.rev + '）。<br>直接提交会把别的设备上的改动覆盖掉。',
      ok: '载入云端版本',
      alt: '用本机覆盖云端',
      onOk: function () { applyRemote(body.rev, body.data, null, body.hash); },
      onAlt: function () {
        baseRev = body.rev;
        baseHash = body.hash || '';
        try { _set.call(localStorage, HASHK, baseHash); } catch (e) {}
        forceOnce = true;
        push();
      }
    });
  }

  /* 服务端保护闸：空库/骤降，需要人明确确认 */
  function onGuard(body) {
    setState('off');
    showPanel({
      title: '提交被拦下：数据量异常',
      desc: esc(body.message || '这次提交会让云端数据大幅减少') + '。<br>如果不是你主动清理，请选择载入云端版本。',
      ok: '载入云端版本',
      alt: '确认就是这样，继续提交',
      onOk: function () { applyRemote(body.rev, body.data, null, body.hash); },
      onAlt: function () { forceOnce = true; push(); }
    });
  }

  /* ---------- 3. 轮询远端 ---------- */
  function poll() {
    if (panelOpen) return;                  // 正在等用户决定，别再动数据
    if (!bootOk) { reconnect(); return; }   // 没连上时每轮都试，不受 dirty 影响
    if (pushing) return;
    if (dirty) { push(); return; }          // 有没推上去的改动就重试
    fetch(api('/api/state', 't=' + Date.now())).then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || typeof res.rev !== 'number') { setState('off'); return; }
        if (res.rev <= baseRev) { setState('ok'); return; }
        var raw = JSON.stringify(res.data);
        if (raw === lastRaw) {
          baseRev = res.rev;
          baseHash = res.hash || baseHash;
          try {
            _set.call(localStorage, REVK, String(res.rev));
            _set.call(localStorage, HASHK, baseHash);
          } catch (e) {}
          return;
        }
        onRemote(res.rev, res.data, raw, res.hash);
      }).catch(function () { setState('off'); });
  }

  function onRemote(rev, data, raw, hash) {
    // 页面在后台时静默应用（用户看不见，不会被打断）；前台一律给提示，不擅自刷新
    if (document.hidden && !dirty) { applyRemote(rev, data, raw, hash); return; }
    showPill(rev, data, raw, hash);
  }


  function applyRemote(rev, data, raw, hash) {
    window.__wbApplying = true;
    try {
      _set.call(localStorage, KEY, raw || JSON.stringify(data));
      _set.call(localStorage, REVK, String(rev));
      if (hash) _set.call(localStorage, HASHK, hash);
    } catch (e) {}
    baseRev = rev;
    lastRaw = raw || JSON.stringify(data);
    dirty = false;
    location.reload();
  }

  /* 启动补连：拉取失败后每隔几秒重试，连上再决定怎么合并 */
  function reconnect() {
    fetch(api('/api/state', 't=' + Date.now())).then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res || typeof res.rev !== 'number') { setState('readonly'); return; }
        bootOk = true;
        if (res.rev > baseRev) {
          if (userTouched || dirty) {
            if (resolveStale(res)) return;      // 纯增量先自动合并
            showPanel({
              title: '连上云端了，但两端都有改动',
              desc: '云端 rev ' + res.rev + '，本机停在 rev ' + baseRev + '。<br>请选择保留哪一边，另一边会被覆盖。',
              ok: '载入云端版本',
              alt: '用本机覆盖云端',
              onOk: function () { applyRemote(res.rev, res.data, null, res.hash); },
              onAlt: function () { baseRev = res.rev; forceOnce = true; push(); }
            });
            return;
          }
          applyRemote(res.rev, res.data, null, res.hash);
          return;
        }
        if (res.rev < baseRev) { baseRev = res.rev; dirty = true; }
        baseHash = res.hash || '';
        try { _set.call(localStorage, HASHK, baseHash); } catch (e) {}
        setState('ok');
        push();
      }).catch(function () { setState(bootOk ? 'off' : 'readonly'); });
  }

  /* ---------- 界面 ---------- */
  var stateEl = null, pillEl = null, panelEl = null, pendingRemote = null;
  var panelOpen = false;

  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  function setState(s) {
    if (!stateEl) return;
    var map = {
      ok: ['☁', '已同步', 'var(--ok)', '云端同步正常'],
      syncing: ['↑', '同步中', 'var(--accent)', '正在上传'],
      off: ['⚠', '待同步', 'var(--mid)', '云端暂时连不上，改动只存在本机'],
      readonly: ['⚠', '只读', 'var(--hi)', '没能读到云端，本次不上传，避免覆盖云端数据']
    };
    var it = map[s] || map.ok;
    stateEl.textContent = it[0] + ' ' + it[1];
    stateEl.style.color = it[2];
    stateEl.title = it[3];
  }

  function showPill(rev, data, raw, hash) {
    pendingRemote = { rev: rev, data: data, raw: raw, hash: hash };
    if (!pillEl) {
      pillEl = document.createElement('button');
      pillEl.type = 'button';
      pillEl.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:9999;' +
        'display:flex;align-items:center;gap:8px;padding:9px 15px;border-radius:10px;' +
        'background:var(--card);border:1px solid var(--accent);color:var(--accent-text);' +
        'font-size:13px;box-shadow:var(--shadow);cursor:pointer';
      document.body.appendChild(pillEl);
    }
    pillEl.innerHTML = '☁ 其他设备更新了这个工作台 <b style="text-decoration:underline">点此载入</b>';
    pillEl.onclick = function () {
      var p = pendingRemote; hidePill();
      if (p) applyRemote(p.rev, p.data, p.raw, p.hash);
    };
    pillEl.style.display = 'flex';
  }

  function hidePill() {
    pendingRemote = null;
    if (pillEl) pillEl.style.display = 'none';
  }

  function showPanel(o) {
    if (panelOpen) return;                  // 已有决策面板，不叠加、不替换
    panelOpen = true;
    hidePill();
    if (!panelEl) {
      panelEl = document.createElement('div');
      panelEl.style.cssText = 'position:fixed;inset:0;z-index:10000;display:flex;' +
        'align-items:center;justify-content:center;background:rgba(0,0,0,.45)';
      document.body.appendChild(panelEl);
    }
    panelEl.innerHTML =
      '<div style="width:min(420px,92vw);background:var(--card);border:1px solid var(--line2);' +
      'border-radius:14px;padding:20px 20px 16px;box-shadow:var(--shadow);color:var(--text)">' +
      '<div style="font-size:15px;font-weight:600;margin-bottom:8px">' + esc(o.title) + '</div>' +
      '<div style="font-size:13px;line-height:1.7;color:var(--text2)">' + o.desc + '</div>' +
      '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:18px">' +
      '<button data-r="alt" style="padding:7px 14px;border-radius:8px;border:1px solid var(--line2);' +
      'color:var(--text2)">' + esc(o.alt) + '</button>' +
      '<button data-r="ok" style="padding:7px 16px;border-radius:8px;background:var(--accent);' +
      'color:#fff;font-weight:600">' + esc(o.ok) + '</button></div></div>';
    panelEl.style.display = 'flex';
    panelEl.querySelector('[data-r="ok"]').onclick = function () { hidePanel(); o.onOk(); };
    panelEl.querySelector('[data-r="alt"]').onclick = function () { hidePanel(); o.onAlt(); };
  }

  function hidePanel() { panelOpen = false; if (panelEl) panelEl.style.display = 'none'; }

  function mountBadge() {
    var brand = document.querySelector('.brand');
    if (!brand || document.getElementById('wbSyncState')) return;
    stateEl = document.createElement('span');
    stateEl.id = 'wbSyncState';
    stateEl.style.cssText = 'margin-left:10px;font-size:11px;font-weight:500;color:var(--ok);' +
      'padding:1px 7px;border-radius:20px;border:1px solid var(--line);white-space:nowrap';
    brand.appendChild(stateEl);
    setState(bootOk ? 'ok' : 'readonly');
  }

  ['pointerdown', 'keydown', 'input'].forEach(function (ev) {
    document.addEventListener(ev, function () {
      lastAct = Date.now();
      userTouched = true;
    }, true);
  });

  window.addEventListener('beforeunload', function () { if (dirty && bootOk) push(); });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { mountBadge(); if (dirty && bootOk) push(); });
  } else { mountBadge(); if (dirty && bootOk) push(); }

  setInterval(poll, 5000);

  window.__wbSync = {
    rev: function () { return baseRev; },
    hash: function () { return baseHash; },
    dirty: function () { return dirty; },
    bootOk: function () { return bootOk; },
    touched: function () { return userTouched; },
    /* 一键清空卡片：由页面先改好 localStorage，再调这里立即带意图推送 */
    clearCards: function () {
      clearIntentOnce = true;
      dirty = true;
      clearTimeout(timer);
      push();
    },
    push: push,
    poll: poll,
    client: clientId
  };
})();
