# -*- coding: utf-8 -*-
"""WorkBuddy 适配器（阶段 2 · Tier 2 官方 CLI 直连）"""
import os

from .codebuddy_base import CodeBuddyFamilyAdapter


class WorkBuddyAdapter(CodeBuddyFamilyAdapter):
    id = "workbuddy"
    name = "WorkBuddy"
    color = "#e0447d"
    tier = "t2"
    tier_label = "Tier 2 CLI 直连"
    app_root = os.path.expandvars(r"%LOCALAPPDATA%\Programs\WorkBuddy")
    home_dir = os.path.expanduser(r"~\.workbuddy")
    vscdb_path = os.path.expandvars(r"%APPDATA%\WorkBuddy\codebuddy-sessions.vscdb")
    exe_candidates = [
        r"%LOCALAPPDATA%\Programs\WorkBuddy\WorkBuddy.exe",
    ]
