# -*- coding: utf-8 -*-
"""WorkBuddy AI 适配器（阶段 4 · Tier 2 官方 CLI 直连）"""
import os

from .codebuddy_base import CodeBuddyFamilyAdapter


class WorkBuddyAIAdapter(CodeBuddyFamilyAdapter):
    id = "workbuddy_ai"
    name = "WorkBuddy AI"
    color = "#b8791a"
    tier = "t2"
    tier_label = "Tier 2 CLI 直连"
    app_root = r"D:\WB_net\WorkBuddyAI"
    home_dir = os.path.expanduser(r"~\.workbuddy-ai")
    vscdb_path = ""
    exe_candidates = [
        r"D:\WB_net\WorkBuddyAI\WorkBuddyAI.exe",
    ]
