#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
todo_ai_service.py — 待办看板 AI 智能周工作分配服务
==================================================
分配规则（严格校验 + AI 语义微调 + 确定性兜底）：
  1. 仅针对未完成（status != 'done'）、非「待机」（days 不含 'standby'）、且尚未分配工作日期或工作时段的卡片。
  2. 普通卡片绝不分配到「下班后」（afterwork），只有标记为「个人事项」（tag == 'personal'）的卡片可以分配到下班后。
  3. 周一～周五分配比例约为 1 : 1 : 1 : 1 : 0.5。
  4. 一天内工作时段分配比例约为 上午 : 下午 : 晚上 = 2 : 3 : 3。
"""
import json
import re

import ai_service

VALID_DAYS = ("1", "2", "3", "4", "5")
WORK_SLOTS = ("morning", "afternoon", "evening")
ALL_SLOTS = ("morning", "afternoon", "evening", "afterwork")

DAY_WEIGHTS = {"1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0, "5": 0.5}
WORK_SLOT_WEIGHTS = {"morning": 2.0, "afternoon": 3.0, "evening": 3.0}

DAY_NAMES = {"1": "周一", "2": "周二", "3": "周三", "4": "周四", "5": "周五"}
SLOT_NAMES = {"morning": "上午", "afternoon": "下午", "evening": "晚上", "afterwork": "下班后"}

PRIO_ORDER = {"hi": 0, "mid": 1, "low": 2}

SYSTEM_PROMPT = """你是严谨高效的个人日程规划助手。请把用户「尚未安排完整日期或时段」的工作卡片合理分配到本周（周一～周五）与时段（上午 / 下午 / 晚上 / 下班后），并只输出合法 JSON 对象。

必须严格遵守以下硬性规则：
1. 只输出我给你的待分配卡片 ID，不要编造或遗漏任何一张。
2. 如果卡片标注 need="day"，只分配 day（保持原 slot 不变）；如果 need="slot"，只分配 slot（保持原 day 不变）；如果 need="both"，同时分配 day 和 slot。
3. 普通卡片（personal=false）的 slot 只能是 "morning"、"afternoon" 或 "evening"，绝不允许设为 "afterwork"。
4. 只有个人事项（personal=true）可以设为 "afterwork"（优先考虑下班后，除非已指定其他时段）。
5. 结合已有排期总数，使分配后的整体数量贴近目标比例：
   - 周一(1) : 周二(2) : 周三(3) : 周四(4) : 周五(5) ≈ 1 : 1 : 1 : 1 : 0.5
   - 上午(morning) : 下午(afternoon) : 晚上(evening) ≈ 2 : 3 : 3
6. 高优先级（hi）尽量排在周内靠前（周一～周三），相近主题尽量归在相邻时段减少切换，预计时长较长的优先放下午或晚上。

严格只输出如下 JSON 格式（不要加 markdown 说明）：
{
  "summary": "一句话总结分配思路（≤50字）",
  "assignments": [
    {"id": "卡片id", "day": "1", "slot": "afternoon", "reason": "≤16字简短理由"}
  ]
}"""


def _extract_valid_days(card):
    raw = card.get("days") or []
    if not isinstance(raw, list):
        return []
    return [str(d) for d in raw if str(d) in VALID_DAYS]


def _is_standby(card):
    raw = card.get("days") or []
    return isinstance(raw, list) and "standby" in [str(x) for x in raw]


def _extract_valid_slot(card):
    s = str(card.get("slot") or "").strip()
    return s if s in ALL_SLOTS else ""


def _card_weight(card):
    """估算单张卡片权重（默认 1.0，不让时长异常值扰乱比例）。"""
    return 1.0


def _pick_weighted_min(counts, weights, allowed_keys):
    total_w = sum(weights[k] for k in allowed_keys) or 1.0
    total_c = sum(counts[k] for k in allowed_keys) + 1.0
    best_k = allowed_keys[0]
    best_score = None
    for k in allowed_keys:
        target = total_c * (weights[k] / total_w)
        # 差值越小（越欠配额）越优先；相同欠额下优先权重大的
        deficit = counts[k] - target
        score = (deficit, counts[k] / (weights[k] or 1.0), -weights[k])
        if best_score is None or score < best_score:
            best_score = score
            best_k = k
    return best_k


def _deterministic_assign(eligible, day_counts, slot_counts):
    dc = dict(day_counts)
    sc = dict(slot_counts)
    # 先排高优先级与普通卡片
    ordered = sorted(eligible, key=lambda c: (
        PRIO_ORDER.get(c["prio"], 1),
        1 if c["isPersonal"] else 0,
        c["title"],
    ))
    out = {}
    for c in ordered:
        need = c["need"]
        chosen_day = c["oldDays"][0] if c["oldDays"] else ""
        chosen_slot = c["oldSlot"]

        if need in ("both", "day"):
            chosen_day = _pick_weighted_min(dc, DAY_WEIGHTS, list(VALID_DAYS))
            dc[chosen_day] += 1

        if need in ("both", "slot"):
            if c["isPersonal"]:
                chosen_slot = "afterwork"
                sc["afterwork"] += 1
            else:
                chosen_slot = _pick_weighted_min(sc, WORK_SLOT_WEIGHTS, list(WORK_SLOTS))
                sc[chosen_slot] += 1
        elif not c["isPersonal"] and chosen_slot == "afterwork":
            # 防御性校验：普通卡片不该落在下班后（若已有则保留不强改）
            pass

        reason = "个人事项优先下班后" if (c["isPersonal"] and chosen_slot == "afterwork" and need in ("both", "slot")) else (
            "按 1:1:1:1:0.5 / 2:3:3 均衡补齐"
        )
        out[c["id"]] = {
            "day": chosen_day,
            "slot": chosen_slot,
            "reason": reason,
        }
    return out


def _extract_json_obj(text):
    raw = str(text or "").strip()
    m_fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.I)
    if m_fence:
        raw = m_fence.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start:end + 1]
    return json.loads(raw)


def _compute_stats(before_day, after_day, before_slot, after_slot):
    return {
        "beforeDay": before_day,
        "afterDay": after_day,
        "beforeSlot": before_slot,
        "afterSlot": after_slot,
        "dayWeights": DAY_WEIGHTS,
        "workSlotWeights": WORK_SLOT_WEIGHTS,
        "targetDayRatio": "1 : 1 : 1 : 1 : 0.5",
        "targetSlotRatio": "2 : 3 : 3",
    }


def plan_weekly_schedule(cards, today_weekday=None):
    if not isinstance(cards, list):
        cards = []

    open_cards = [c for c in cards if isinstance(c, dict) and c.get("status") != "done"]
    before_day = {d: 0 for d in VALID_DAYS}
    before_slot = {s: 0 for s in ALL_SLOTS}
    eligible = []
    skipped_standby = 0
    skipped_already = 0

    for c in open_cards:
        if _is_standby(c):
            skipped_standby += 1
            continue
        vdays = _extract_valid_days(c)
        vslot = _extract_valid_slot(c)
        for d in vdays:
            before_day[d] += 1
        if vslot:
            before_slot[vslot] += 1

        if vdays and vslot:
            skipped_already += 1
            continue
        need = "both" if (not vdays and not vslot) else ("day" if not vdays else "slot")
        eligible.append({
            "id": str(c.get("id") or ""),
            "title": str(c.get("title") or "未命名任务").strip()[:80],
            "prio": str(c.get("prio") or "mid"),
            "tag": "personal" if c.get("tag") == "personal" else "",
            "isPersonal": c.get("tag") == "personal",
            "dur": str(c.get("dur") or "").strip(),
            "note": str(c.get("note") or "").strip()[:120],
            "need": need,
            "oldDays": vdays,
            "oldSlot": vslot,
        })

    if not eligible:
        return {
            "ok": True,
            "empty": True,
            "message": "当前没有需要分配日期或时段的非待机卡片（待机 %d 张、已排齐 %d 张）" % (skipped_standby, skipped_already),
            "assignments": [],
            "skippedStandby": skipped_standby,
            "skippedAlready": skipped_already,
            "stats": _compute_stats(before_day, dict(before_day), before_slot, dict(before_slot)),
        }

    # 默认确定性兜底计划
    fallback_map = _deterministic_assign(eligible, before_day, before_slot)
    ai_map = {}
    ai_summary = ""
    used_fallback = False
    fallback_reason = ""
    model_used = ""

    if ai_service.is_configured():
        cfg = ai_service.get_config(mask_secret=False)
        model_used = cfg.get("model") or ""
        prompt_payload = {
            "todayWeekday": today_weekday,
            "existingDayCounts": before_day,
            "existingSlotCounts": before_slot,
            "targetDayRatio": {"1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0, "5": 0.5},
            "targetWorkSlotRatio": {"morning": 2, "afternoon": 3, "evening": 3},
            "cardsToAssign": [
                {
                    "id": c["id"],
                    "title": c["title"],
                    "prio": c["prio"],
                    "personal": c["isPersonal"],
                    "dur": c["dur"],
                    "need": c["need"],
                    "oldDays": c["oldDays"],
                    "oldSlot": c["oldSlot"],
                }
                for c in eligible
            ],
        }
        user_text = "请根据规则分配以下待办卡片，直接返回 JSON：\n" + json.dumps(prompt_payload, ensure_ascii=False, indent=2)
        try:
            raw = ai_service.call_ai(cfg, SYSTEM_PROMPT, user_text, vision_images=None, temperature_override=0.2)
            parsed = _extract_json_obj(raw)
            if isinstance(parsed, dict):
                ai_summary = str(parsed.get("summary") or "").strip()[:120]
                for item in (parsed.get("assignments") or []):
                    if not isinstance(item, dict):
                        continue
                    cid = str(item.get("id") or "")
                    if cid:
                        ai_map[cid] = item
            if not ai_map:
                used_fallback = True
                fallback_reason = "AI 返回格式未识别，已按权重比例自动分配"
        except Exception as e:
            used_fallback = True
            fallback_reason = "AI 调用异常，已切换规则引擎均衡分配：%s" % str(e)[:100]
    else:
        used_fallback = True
        fallback_reason = "尚未配置全局 AI，已使用内置 1:1:1:1:0.5 / 2:3:3 规则引擎分配"

    # 严格后置校验与统计（杜绝越权改动已有排期或把普通任务塞进下班后）
    after_day = dict(before_day)
    after_slot = dict(before_slot)
    final_assignments = []

    for c in eligible:
        cid = c["id"]
        ai_item = ai_map.get(cid) or {}
        fb_item = fallback_map[cid]

        if c["need"] == "slot":
            # 保留已有日期
            final_days = list(c["oldDays"])
        else:
            raw_day = str(ai_item.get("day") or "").strip()
            if raw_day not in VALID_DAYS:
                raw_day = fb_item["day"]
            final_days = [raw_day]
            after_day[raw_day] += 1

        if c["need"] == "day":
            # 保留已有时段
            final_slot = c["oldSlot"]
        else:
            raw_slot = str(ai_item.get("slot") or "").strip()
            if raw_slot not in ALL_SLOTS:
                raw_slot = fb_item["slot"]
            if not c["isPersonal"] and raw_slot == "afterwork":
                raw_slot = _pick_weighted_min(after_slot, WORK_SLOT_WEIGHTS, list(WORK_SLOTS))
            final_slot = raw_slot
            after_slot[raw_slot] += 1

        reason = str(ai_item.get("reason") or "").strip()[:36] or fb_item["reason"]
        final_assignments.append({
            "id": cid,
            "title": c["title"],
            "prio": c["prio"],
            "tag": c["tag"],
            "isPersonal": c["isPersonal"],
            "dur": c["dur"],
            "need": c["need"],
            "oldDays": c["oldDays"],
            "oldSlot": c["oldSlot"],
            "days": final_days,
            "slot": final_slot,
            "reason": reason,
        })

    # 按星期、时段排序便于预览
    slot_rank = {s: i for i, s in enumerate(ALL_SLOTS)}
    final_assignments.sort(key=lambda x: (
        int(x["days"][0]) if x["days"] else 9,
        slot_rank.get(x["slot"], 9),
        PRIO_ORDER.get(x["prio"], 1),
    ))

    if not ai_summary:
        ai_summary = (
            fallback_reason if used_fallback
            else ("已按周一～周五 1:1:1:1:0.5 与 上/下/晚 2:3:3 比例预排 %d 张卡片" % len(final_assignments))
        )

    return {
        "ok": True,
        "empty": False,
        "summary": ai_summary,
        "model": model_used or "规则引擎",
        "usedFallback": used_fallback,
        "fallbackReason": fallback_reason,
        "skippedStandby": skipped_standby,
        "skippedAlready": skipped_already,
        "assignments": final_assignments,
        "stats": _compute_stats(before_day, after_day, before_slot, after_slot),
    }
