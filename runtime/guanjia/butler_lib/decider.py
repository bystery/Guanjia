# -*- coding: utf-8 -*-
"""butler_lib.decider — 默认模式决策器（零推理决策表）+ 上浮规则。

当前设计约束（决策表只记当前有效事实，不记实验历史）：
- 免费优先：free_model 必须显式指定已核零倍率的免费模型；Auto 不是免费标签，
  不能当免费档用。
- cost_confirmed=False（免费档未核实/仅为假设/费用性质 unknown）→ 禁止进入
  默认自动派发；点名时上浮 billing_wall 确认，防止静默花费。
- wired 由 REGISTRY 决定（本入口是否已接执行配方）；未接线路不自动选，
  点名未接 → 上浮 user_business_fork。
- 上浮只允许三类：login_missing / billing_wall / user_business_fork。
"""
from __future__ import annotations

from .backends import REGISTRY

# ── 路线表：免费优先决策事实；wired=本入口已接执行配方（由 REGISTRY 决定）──
ROUTES = {
    "workbuddy_cli": {
        "status": "PASS",
        "free_model": "hy3",
        "free_evidence": "hy3 零倍率，实测 cost_usd=0",
        "cost_confirmed": True,
    },
    "workbuddy_ai_cli": {
        "status": "PASS",
        "free_model": "hy3",
        "free_evidence": "hy3 零倍率，实测 cost_usd=0；.ai endpoint 分 account",
        "cost_confirmed": True,
    },
    "qoderwork_cn_cli": {
        "status": "PASS",
        "free_model": "Qwen3.8-Flash",
        "free_evidence": "Qwen3.8-Flash 实测 total_credits=0；Auto 被额度门拒，须显式指定模型",
        "cost_confirmed": True,
    },
    "qoder_cli": {
        "status": "PASS（费用性质待确认）",
        "free_model": None,
        "free_evidence": "credits 扣减 billable=true，费用性质未核实，无已确认免费档",
        "cost_confirmed": False,
    },
    "qoder_cn_cli": {
        "status": "PASS（费用性质待确认）",
        "free_model": None,
        "free_evidence": "credits 为 Teams 包含额度扣减（非现金），性质待用户确认；无免费档 → 不进默认派发，点名时上浮确认",
        "cost_confirmed": False,
    },
    "codex_cli": {
        "status": "PASS（费用性质待确认）",
        "free_model": None,
        "free_evidence": "Codex 走 ChatGPT 订阅额度（5h/7d 窗口，planType 区分档位）；无已确认免费档",
        "cost_confirmed": False,
    },
    "zcode_cli": {
        "status": "WIRED（免费档为假设）",
        "free_model": "GLM-5.2-sophnet",
        "free_evidence": "GLM-5.2-sophnet 免费档为未证实的假设，无真实计费证据；app-server 不暴露 cost_usd，credits unknown 如实",
        "cost_confirmed": False,  # 免费档是假设非已证；金额不暴露 → unknown 如实，禁自动派发
    },
    "zcode_gui": {
        "status": "UNWIRED",
        "free_model": None,
        "free_evidence": "免费候选未核实",
        "cost_confirmed": False,
    },
    "antigravity_cli": {
        "status": "PASS（容量档已核）",
        "free_model": "gemini-3.8-flash-low",
        "free_evidence": "gemini-3.8-flash-low included quota 容量档已核（paid budget 0），可派发",
        "cost_confirmed": True,  # 容量档（included quota）先核后发；现金额 unknown 如实
    },
    "antigravity_gui": {
        "status": "UNWIRED",
        "free_model": None,
        "free_evidence": "免费候选未核实",
        "cost_confirmed": False,
    },
    "workbuddy_gui": {
        "status": "PASS",
        "free_model": "Hy3",
        "free_evidence": "Hy3 限时免费零倍率（GUI 选择器标签）",
        "cost_confirmed": True,
    },
    "qoderwork_cn_gui": {
        "status": "PARTIAL",
        "free_model": None,
        "free_evidence": "effort/费用未实测",
        "cost_confirmed": False,
    },
}

# 证据只作当前决策事实描述；接线与默认顺序由 REGISTRY 决定。
for route, info in ROUTES.items():
    info["wired"] = route in REGISTRY
for route in REGISTRY:
    ROUTES.setdefault(route, {
        "status": "registered", "free_model": None, "free_evidence": "unknown",
        "cost_confirmed": False, "wired": True,
    })

DEFAULT_PERMISSION = "fullAccess"  # 默认完全访问（CLI 路线经参数/标志注入，无产品级弹窗）

