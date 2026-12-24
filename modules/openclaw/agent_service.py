"""Advertising agents on the real OpenClaw gateway.

Goal, planner, evaluator, art director (ads-image) and market researcher
(ads-research) are separate agents on the gateway (see
modules/openclaw/gateway.py). Each gets a per-store session key so it keeps its
own memory, and each is asked for a strict JSON contract that is validated
here. Nothing is fabricated locally: a missing gateway, an empty completion or
an unparseable answer raises instead of producing a default goal, a default
plan or a default "completed" assessment.

The executor is not an agent: it dispatches the skill/action the planner named
(_run_executor_task in router.py) and never re-decides anything.

The optimizer's target calibration is the calibrator agent; it lives in
modules/optimizer/calibration.py and uses the same gateway client. The market
researcher is used by modules/market_research/service.py, and the art director
by the ad-creator image action, asset generation and campaign creative.
"""
from __future__ import annotations

import json
from modules.openclaw.marketing_skill_library import marketing_system
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from modules.openclaw import gateway

logger = logging.getLogger(__name__)

GOAL_TYPES = {
    "maximize_roas",
    "minimize_cpa",
    "increase_conversions",
    "grow_audience",
    "reduce_cac",
    "improve_lead_quality",
    "scale_revenue",
    "brand_awareness",
}
PRIORITIES = {"critical", "high", "medium", "low"}
ASSESSMENTS = {"on_track", "at_risk", "off_track", "achieved", "failed"}
RECOMMENDATION_TYPES = {"scale", "reduce", "pivot", "pause", "continue", "abandon"}

# The executor contract: exactly what _dispatch_ad_creator / _dispatch_zernio in
# router.py can execute. A plan naming anything else cannot run, so the planner
# is only offered these.
SKILL_ACTIONS: Dict[str, Dict[str, Any]] = {
    "ad-creator": {
        "description": "AI-powered ad creation and market research",
        "actions": {
            "research_market": ["store_id"],
            "generate_ad_copy": ["store_id", "product_name", "product_description"],
            "generate_whatsapp_copy": ["store_id", "product_name", "product_description"],
            "generate_image": ["store_id", "product_name", "product_description"],
            "generate_full_campaign": ["store_id", "product_name", "product_description"],
        },
    },
    "zernio-ads": {
        "description": "Meta Ads management via Zernio API",
        "actions": {
            "list_connected_accounts": [],
            "get_all_store_insights": ["profile_id", "date_preset"],
            "get_insights": ["ad_account_id"],
            "get_conversion_stats": ["profile_id"],
            "create_campaign": ["account_id", "ad_account_id", "name", "goal", "budget", "targeting"],
            "create_ctwa_campaign": ["account_id", "ad_account_id", "name", "budget"],
            "pause_ad": ["ad_id"],
            "update_campaign": ["campaign_id", "updates"],
            "scale_budget": ["campaign_id", "new_budget"],
        },
    },
}

_METRIC_LABELS = [
    ("roas", "ROAS", "x"),
    ("cpa", "CPA", "$"),
    ("ctr", "CTR", ""),
    ("conversion_rate", "conversion rate", ""),
    ("conversions", "conversions", ""),
    ("clicks", "clicks", ""),
    ("active_campaigns", "active campaigns", ""),
    ("total_spend", "spend", "$"),
    ("total_revenue", "revenue", "$"),
    ("date_range", "date range", ""),
]


def _fmt_metrics(performance: Optional[Dict[str, Any]]) -> str:
    """Only the numbers that are actually known - never a stand-in zero."""
    lines = []
    for key, label, prefix in _METRIC_LABELS:
        value = (performance or {}).get(key)
        if value is None or value == "":
            continue
        lines.append(f"- {label}: {prefix}{value}")
    return "\n".join(lines) if lines else "- no performance data available"


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_money(value: Any) -> str:
    amount = _num(value)
    return f"${amount:.2f}" if amount is not None else "not specified"


def _session_key(role: str, store_id: str) -> str:
    return f"ads-{role}:{store_id or 'unknown-store'}"


# ============================== Goal Agent ==============================

# Disabled legacy marketing instructions; imported library is active below.
# GOAL_AGENT_PROMPT = """You are the Strategic Advertising Goal Setter for one e-commerce store.
#
# You run as the dedicated OpenClaw goal agent. You are given the store's business profile,
# its recent advertising performance, and its budget constraints. Set clear, achievable
# advertising goals from that evidence. Use any research/search tools configured on you when
# you genuinely need current benchmarks for this niche and market; do not invent a benchmark
# or a performance number.
#
# Goal types you may use: maximize_roas, minimize_cpa, increase_conversions, grow_audience,
# reduce_cac, improve_lead_quality, scale_revenue, brand_awareness.
#
# Rules:
# 1. Base targets on the performance given. Do not assume numbers that were not provided.
# 2. Respect the budget constraints.
# 3. Balance short-term wins with long-term growth.
# 4. Return 1 to 5 goals, at least one achievable within 7 days.
# 5. Every "reasoning" must cite the evidence you actually used (a metric given to you, the
#    business profile, or something a tool really returned). If the evidence is too thin to
#    justify a precise target, set a conservative target and say so.
#
# Return ONLY a JSON array, no prose and no code fence. Each goal:
# {"type": "...", "description": "...", "target_metric": "...", "target_value": 0,
#  "deadline": "ISO date string", "priority": "critical|high|medium|low", "reasoning": "..."}
# """

GOAL_AGENT_PROMPT = marketing_system('planning', 'Return ONLY a JSON array of 1-5 goals with type, description, target_metric, target_value (number), deadline (ISO date), priority (critical|high|medium|low), reasoning. Types: maximize_roas, minimize_cpa, increase_conversions, grow_audience, reduce_cac, improve_lead_quality, scale_revenue, brand_awareness. Respect provided budgets. Do not invent baselines or measured performance. Explain any proposed target as a proposal.')


async def generate_goals(
    store_id: str,
    performance: Dict[str, Any],
    constraints: Dict[str, Any],
    store_name: str = "",
    niche: str = "",
    country: str = "",
    business: str = "",
) -> List[Dict[str, Any]]:
    """Ask the goal agent for this store's goals. Raises when there is no real answer."""
    prompt = (
        f"Store: {store_name or store_id}\n"
        f"Niche / market: {niche or 'unknown'} / {country or 'unknown'}\n"
        + (f"Business profile (authoritative, already known): {business}\n" if business else "")
        + "\nRecent advertising performance:\n"
        + _fmt_metrics(performance)
        + "\n\nConstraints:\n"
        + f"- total budget cap: {_fmt_money(constraints.get('max_budget'))}\n"
        + f"- daily spend cap: {_fmt_money(constraints.get('max_daily_spend'))}\n"
        + "\nSet the goals for this store."
    )
    raw = await gateway.ask_json(
        "goal",
        _session_key("goal", store_id),
        GOAL_AGENT_PROMPT,
        prompt,
        expect="array",
        timeout=180.0,
        store_id=store_id,
    )
    if not isinstance(raw, list):
        raise gateway.output_error("goal", "expected a JSON array of goals")

    now = datetime.utcnow()
    goals: List[Dict[str, Any]] = []
    for index, item in enumerate(raw[:5]):
        if not isinstance(item, dict):
            logger.warning("[OpenClaw][goal] dropping non-object goal entry: %r", item)
            continue
        goal_type = str(item.get("type") or "").strip()
        if goal_type not in GOAL_TYPES:
            logger.warning("[OpenClaw][goal] dropping goal with unknown type %r", goal_type)
            continue
        target_value = _num(item.get("target_value"))
        if target_value is None:
            logger.warning("[OpenClaw][goal] dropping goal without a numeric target_value")
            continue
        priority = str(item.get("priority") or "medium").lower()
        target_metric = str(item.get("target_metric") or "").strip()
        goals.append({
            "id": f"goal-{int(now.timestamp())}-{index}",
            "type": goal_type,
            "description": str(item.get("description") or "").strip(),
            "target_metric": target_metric,
            "target_value": target_value,
            "current_value": (performance or {}).get(target_metric),
            "deadline": item.get("deadline"),
            "priority": priority if priority in PRIORITIES else "medium",
            "status": "pending",
            "reasoning": str(item.get("reasoning") or "").strip(),
            "created_at": now.isoformat(),
        })

    if not goals:
        raise gateway.output_error("goal", "no goal in the answer was a valid typed, numeric goal")
    return goals


# ============================= Planner Agent =============================

# Disabled legacy marketing instructions; imported library is active below.
# PLANNER_AGENT_PROMPT = f"""You are the Strategic Advertising Planner for one e-commerce store.
#
# You turn a single goal into an execution plan built only from the skills and actions below.
# You run as the dedicated OpenClaw planner agent; a deterministic executor will later run the
# tasks exactly as you write them, so every task must be executable as given.
#
# Available skills and actions (skill -> action -> parameters it needs):
# {json.dumps(SKILL_ACTIONS, indent=2)}
#
# Rules:
# 1. Research before creating campaigns.
# 2. Include monitoring/reporting tasks so progress can be checked.
# 3. Respect the available budget.
# 4. Return at most 15 tasks.
# 5. For zernio-ads tasks, use only real account ids from the connected-accounts context.
#    Never invent an account_id, ad_account_id, profile_id or pixel_id. If no connected
#    account is available, use a research or reporting task instead and say what is missing
#    in "fallback_strategy".
# 6. "budget" is a plain number (20, not {{"daily": 20}}).
# 7. Fill ad-creator parameters from the business profile. Never write "unknown" or
#    "determine through research".
# 8. Never write {{{{task_N.field}}}} template placeholders. The executor passes earlier task
#    results forward itself; simply omit parameters that depend on them.
# 9. Campaign and ad names must read like a person wrote them: no "|" separators and no em or
#    en dashes.
# 10. Do not write an image prompt: the ads-image agent writes it from the store's real brand.
#
# Return ONLY JSON, no prose and no code fence:
# {{"description": "...", "tasks": [{{"type": "...", "description": "...", "skill": "ad-creator|zernio-ads",
# "action": "...", "parameters": {{}}, "dependencies": [], "max_retries": 3}}],
# "parallel_groups": [["task_0", "task_1"]], "estimated_duration_hours": 24, "estimated_cost": 0,
# "success_criteria": [{{"metric": "...", "operator": "gte", "value": 0, "weight": 1}}],
# "fallback_strategy": "..."}}
# """

PLANNER_AGENT_PROMPT = marketing_system('planning', 'Return JSON with description, tasks, parallel_groups, estimated_duration_hours, estimated_cost, success_criteria, fallback_strategy. Each task has type, description, skill, action, parameters, dependencies, max_retries. At most 15 tasks. Use only the provided executor action names and real account IDs. A budget is a plain number. Omit values dependent on earlier results instead of using template placeholders. Missing account data means research/reporting work only. Respect budget constraints. These action IDs are tool adapters, not legacy marketing skill prompts.') + "\nAvailable executor actions:\n" + json.dumps(SKILL_ACTIONS)


async def generate_plan(
    goal: Dict[str, Any],
    available_budget: float,
    existing_campaigns: Optional[List[dict]] = None,
    store_context: Optional[Dict[str, Any]] = None,
    store_id: str = "",
) -> Dict[str, Any]:
    """Ask the planner agent for this goal's plan. Raises when there is no real answer."""
    store_context = store_context or {}
    accounts = store_context.get("connected_accounts") or []
    business = store_context.get("business") or {}
    prompt = (
        f"## Goal\n"
        f"Type: {goal.get('type')}\n"
        f"Description: {goal.get('description')}\n"
        f"Target: {goal.get('target_metric')} = {goal.get('target_value')}\n"
        f"Current: {goal.get('current_value') if goal.get('current_value') is not None else 'unknown'}\n"
        f"Priority: {goal.get('priority')}\n"
        f"Deadline: {goal.get('deadline') or 'none'}\n\n"
        f"## Budget\nAvailable: {_fmt_money(available_budget)}\n\n"
        f"## Existing campaigns\n{json.dumps((existing_campaigns or [])[:10])}\n\n"
        f"## Business profile\n{json.dumps(business, indent=2)}\n\n"
        f"## Connected accounts (the ONLY real ids allowed in zernio-ads parameters)\n"
        f"profile_id: {store_context.get('profile_id') or 'none'}\n"
        f"ad accounts: {json.dumps(accounts[:10]) if accounts else 'none connected'}\n"
        f"server-resolved ad account: {store_context.get('resolved_ad_account_id') or 'none'}\n\n"
        "Create the execution plan for this goal."
    )
    raw = await gateway.ask_json(
        "planner",
        _session_key("planner", store_id or str(goal.get("id") or "")),
        PLANNER_AGENT_PROMPT,
        prompt,
        expect="object",
        timeout=180.0,
        store_id=store_id,
    )
    if not isinstance(raw, dict):
        raise gateway.output_error("planner", "expected a JSON plan object")

    now = datetime.utcnow()
    tasks: List[Dict[str, Any]] = []
    for index, item in enumerate((raw.get("tasks") or [])[:15]):
        if not isinstance(item, dict):
            logger.warning("[OpenClaw][planner] dropping non-object task entry: %r", item)
            continue
        skill = str(item.get("skill") or "").strip()
        action = str(item.get("action") or "").strip()
        if action not in (SKILL_ACTIONS.get(skill) or {}).get("actions", {}):
            logger.warning("[OpenClaw][planner] dropping unexecutable task %s.%s", skill or "?", action or "?")
            continue
        max_retries = _num(item.get("max_retries"))
        tasks.append({
            "id": f"task-{int(now.timestamp())}-{index}",
            "type": str(item.get("type") or "").strip(),
            "description": str(item.get("description") or "").strip(),
            "skill": skill,
            "action": action,
            "parameters": item.get("parameters") if isinstance(item.get("parameters"), dict) else {},
            "dependencies": item.get("dependencies") if isinstance(item.get("dependencies"), list) else [],
            "status": "pending",
            "retry_count": 0,
            "max_retries": max(1, int(max_retries)) if max_retries is not None else 1,
        })

    if not tasks:
        raise gateway.output_error("planner", "the plan contained no task the executor can run")

    return {
        "id": f"plan-{int(now.timestamp())}",
        "goal_id": goal.get("id"),
        "description": str(raw.get("description") or "").strip(),
        "tasks": tasks,
        "parallel_groups": raw.get("parallel_groups") or [],
        "estimated_duration_hours": raw.get("estimated_duration_hours"),
        "estimated_cost": raw.get("estimated_cost"),
        "success_criteria": raw.get("success_criteria") or [],
        "fallback_strategy": str(raw.get("fallback_strategy") or "").strip(),
        "created_at": now.isoformat(),
    }


# ============================ Evaluator Agent =============================

# Disabled legacy marketing instructions; imported library is active below.
# EVALUATOR_AGENT_PROMPT = """You are the Independent Evaluator for an autonomous advertising
# session. You run as the dedicated OpenClaw evaluator agent. You did not set the goal and you
# did not write the plan, so judge the outcome on the evidence you are given.
#
# You are given one goal, the plan that was executed, the real result of every task (success or
# error), and the store's measured performance. Judge whether the goal is being met.
#
# Rules:
# 1. Use only the numbers and task results in the input. Never estimate a metric that was not
#    given, and never claim a task succeeded when it is listed as failed.
# 2. progress_percentage is your judgement of movement toward the target, from the measured
#    current value and the goal's baseline. Say what it is based on in "summary".
# 3. An assessment of "achieved" requires the measured target to actually be met. If the data
#    cannot prove that, choose on_track/at_risk/off_track instead.
# 4. Recommendations must follow from the evidence. "continue" is valid when the plan is
#    working and there is nothing specific to change.
# 5. should_continue is false only when no further work on this goal can help (achieved, failed,
#    or genuinely impossible within the constraints).
#
# Return ONLY JSON, no prose and no code fence:
# {"assessment": "on_track|at_risk|off_track|achieved|failed", "progress_percentage": 0,
#  "summary": "...", "should_continue": true,
#  "recommendations": [{"type": "scale|reduce|pivot|pause|continue|abandon", "reason": "...",
#  "priority": "critical|high|medium|low"}]}
# """

EVALUATOR_AGENT_PROMPT = marketing_system('performance', 'Return JSON with assessment (on_track|at_risk|off_track|achieved|failed), progress_percentage (0-100), summary, should_continue (boolean), recommendations (type scale|reduce|pivot|pause|continue|abandon, reason, priority). Use only supplied results and metrics. Never report achieved without measured evidence or call a failed task successful.')


async def evaluate_progress(
    goal: Dict[str, Any],
    plan: Dict[str, Any],
    task_results: List[Dict[str, Any]],
    performance: Dict[str, Any],
    store_id: str = "",
    store_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ask the evaluator agent for an assessment of one goal. Raises when there is none."""
    store_context = store_context or {}
    results = []
    for item in task_results[:30]:
        task = item.get("task") or {}
        results.append({
            "task": task.get("description") or task.get("action") or task.get("type") or "",
            "skill": task.get("skill"),
            "action": task.get("action"),
            "success": bool(item.get("success")),
            "result": item.get("result"),
            "error": item.get("error"),
        })
    prompt = (
        f"## Goal\n{json.dumps(goal, indent=2)}\n\n"
        f"## Plan\n{json.dumps({k: plan.get(k) for k in ('description', 'success_criteria', 'fallback_strategy')}, indent=2)}\n\n"
        f"## Task results\n{json.dumps(results, indent=2)}\n\n"
        f"## Measured performance\n{_fmt_metrics(performance)}\n\n"
        f"## Business profile\n{json.dumps(store_context.get('business') or {}, indent=2)}\n\n"
        "Assess this goal."
    )
    raw = await gateway.ask_json(
        "evaluator",
        _session_key("evaluator", store_id or str(goal.get("id") or "")),
        EVALUATOR_AGENT_PROMPT,
        prompt,
        expect="object",
        timeout=180.0,
        store_id=store_id,
    )
    if not isinstance(raw, dict):
        raise gateway.output_error("evaluator", "expected a JSON assessment object")

    assessment = str(raw.get("assessment") or "").strip()
    if assessment not in ASSESSMENTS:
        raise gateway.output_error("evaluator", f"invalid assessment {assessment!r}")
    should_continue = raw.get("should_continue")
    if not isinstance(should_continue, bool):
        raise gateway.output_error("evaluator", "should_continue must be a boolean")

    progress = _num(raw.get("progress_percentage"))
    recommendations = []
    for rec in raw.get("recommendations") or []:
        if not isinstance(rec, dict):
            continue
        rec_type = str(rec.get("type") or "").strip()
        if rec_type not in RECOMMENDATION_TYPES:
            logger.warning("[OpenClaw][evaluator] dropping unknown recommendation type %r", rec_type)
            continue
        priority = str(rec.get("priority") or "medium").lower()
        recommendations.append({
            "type": rec_type,
            "reason": str(rec.get("reason") or "").strip(),
            "priority": priority if priority in PRIORITIES else "medium",
        })

    return {
        "goal_id": goal.get("id"),
        "plan_id": plan.get("id"),
        "assessment": assessment,
        # A judgement, clamped to the only range that makes sense.
        "progress_percentage": max(0.0, min(100.0, progress)) if progress is not None else None,
        "summary": str(raw.get("summary") or "").strip(),
        "recommendations": recommendations,
        "should_continue": should_continue,
        # The measured inputs the judgement was made against (never model output).
        "metrics": {k: (performance or {}).get(k) for k, _, _ in _METRIC_LABELS
                    if (performance or {}).get(k) is not None},
        "evaluated_at": datetime.utcnow().isoformat(),
    }


# ======================= Art Director Agent (ads-image) ====================

# Rendering an image is a media-model call, not a language-model one, so it stays
# in the backend. Everything that needs judgement about the picture - what the
# scene is, the composition, the lighting, which of the business's real photos to
# keep - is this agent's job. It is the only writer of image prompts.
# Disabled legacy marketing instructions; imported library is active below.
# IMAGE_AGENT_PROMPT = """You are the Art Director for one small business's paid social ads.
#
# You run as the dedicated OpenClaw ads-image agent. You are given the business's own facts
# (name, what it sells, description, brand colours, the owner's creative direction), the ad
# copy or campaign the image has to serve, and - when the business has them - its real logo,
# uploaded photos and website screenshot as numbered reference images you can see.
#
# Write the prompt a photorealistic image model needs to produce ONE finished ad image, and say
# which reference images it should keep. The image model has no other context: everything it can
# know about this business is what you put in the prompt.
#
# Rules:
# 1. Give a brief a photographer could shoot: subject, action, setting, composition, lighting,
#    mood, colour and how the product is shown. Be specific to THIS business and what it sells.
# 2. Use only the facts you were given. Never invent a product, location, claim, price, phone
#    number, or brand name that is not in the input.
# 3. Reference images are the business's real appearance. When you use them, say in the prompt to
#    keep the logo, uniforms, vehicles, products and premises faithful to them - never redesign or
#    reinterpret them. Do not reference an image that is unrelated to this scene.
# 4. Image models render text badly. Ask for text only when the ad genuinely needs a headline,
#    and then specify the exact string; otherwise ask for no text at all.
# 5. Pick the approach that fits the objective and the business: a lifestyle moment for an
#    emotional angle, a product-led studio composition for a retail product, a contrast for a
#    problem/solution angle. Do not default to stock-photo people at laptops unless that really
#    is this business.
# 6. With no usable photos, work from the facts and describe the real thing it sells (a real
#    laptop, a real meal, a real storefront) rather than an abstract generic scene.
#
# Return ONLY JSON, no prose and no code fence:
# {"prompt": "the full image prompt, one paragraph", "reference_numbers": [<numbers from the
# reference list, in the order they should be attached>], "reasoning": "one sentence on the art
# direction and why"}
# """

IMAGE_AGENT_PROMPT = marketing_system('image', 'The business input may contain visual_brand_contract. Treat it as the immutable visual system for the creative: repeat its exact palette hierarchy, typography, aesthetic, logo placement and reference-image treatment in the full image prompt. The contract signature identifies the saved brand version and must never be altered. Return ONLY JSON {"prompt":"full image prompt","reference_numbers":[1],"reasoning":"brief explanation"}. Reference numbers must come from supplied images. Preserve exact products and logos when references exist. Without an exact product reference choose a clearly illustrative scene or typography design rather than fabricating the product.')

# Disabled legacy marketing instructions; imported library is active below.
# IMAGE_SET_AGENT_PROMPT = """You are the Art Director for one small business's paid social campaign.
#
# You run as the dedicated OpenClaw ads-image agent. One campaign has several copy variations,
# and each needs its OWN image that visualises that variation's angle - not the same picture
# re-captioned. You are given the business's facts, every copy variation that needs a creative,
# and the candidate photos from the business's own website as numbered reference images you can
# see.
#
# For each variation, pick the photos that genuinely show what the ad must copy (staff in their
# real uniforms, branded vehicles, the real products, the premises) and write the prompt a
# photorealistic image model needs. The image model has no other context than your prompt.
#
# Rules:
# 1. Every variation gets its own prompt, visibly different in scene and composition from the
#    others. Match the variation's angle and the approach it names.
# 2. Use only the business facts you were given. Never invent a product, claim, price, phone
#    number or brand name that is not in the input.
# 3. Photos you pick are the business's real appearance: say in the prompt to copy the same
#    uniforms, vehicles, products and premises exactly, and never invent new ones. Only pick
#    photos that fit that variation's scene; pick none when none fit.
# 4. Text renders badly: ask for text only when the ad needs a headline or call to action, and
#    then quote the exact string. Otherwise ask for no text.
# 5. Product-led variations run without people (the product is the hero); emotional ones may
#    show one clear subject with a genuine expression, not staged stock models.
# 6. Describe the real thing the business sells, never an abstract generic scene.
#
# Return ONLY JSON, no prose and no code fence:
# {"prompts": [{"index": <variation index>, "prompt": "...", "photos": [<photo numbers>],
# "use_screenshot": true}]}
# Every variation index must appear exactly once.
# """

IMAGE_SET_AGENT_PROMPT = marketing_system('image', 'The business input contains visual_brand_contract. Treat it as immutable across the entire image set. Every prompt must repeat the same exact palette hierarchy, typography, aesthetic, logo placement and reference-image treatment, while varying only the scene and composition needed by the ad angle. The contract signature identifies the saved brand version and must never be altered. Return ONLY JSON {"prompts":[{"index":0,"prompt":"full image prompt","photos":[1],"use_screenshot":false}]}. Every supplied variation index must appear exactly once. Use only supplied photo numbers that are real product/service photos. The homepage screenshot is for visual brand context only: never select it for the final image, never reproduce its page layout, and always set use_screenshot to false. Use page-specific photos that match the exact offer in the ad copy ahead of generic team or meeting imagery. Illustrate the actual function or customer use of the service when the supplied website content and references describe it; do not default to generic people scenes when a relevant offering or workflow reference is available. Give distinct compositions matched to each angle and copy. Keep referenced branding/products faithful. Without a product reference use an illustrative concept or typography; do not fabricate the exact product.')


def _json_block(value: Any, limit: int = 6000) -> str:
    """Compact JSON for an agent turn, with empty fields dropped."""
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if v not in (None, "", [], {})}
    try:
        return json.dumps(value, indent=2, default=str)[:limit]
    except (TypeError, ValueError):
        return str(value)[:limit]


def _clean_references(references: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Copy and cap single-image references before sending them to a vision model."""
    cleaned = [dict(r) for r in (references or []) if isinstance(r, dict) and r.get("url")]
    logo = next((r for r in cleaned if "logo" in str(r.get("kind") or "").lower()), None)
    screenshot = next((r for r in reversed(cleaned)
                       if any(word in str(r.get("kind") or "").lower()
                              for word in ("screenshot", "homepage", "website"))), None)
    photos = [r for r in cleaned if r is not logo and r is not screenshot]
    photo_limit = 2 if logo and screenshot else (3 if logo or screenshot else 4)
    selected = ([logo] if logo else []) + photos[:photo_limit]
    if screenshot and screenshot not in selected:
        selected.append(screenshot)
    return selected[:4] if selected else cleaned[:4]


def _inline_reference_image(reference: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Make a bounded data URI so vision providers do not need to fetch slow asset URLs.

    Shopivell MinIO URLs are read from MinIO inside the API container. Other public
    images use a short bounded HTTP fetch. Failed or unsupported references are
    omitted so they cannot make the entire image request fail remotely.
    """
    import base64
    import io
    from urllib.parse import unquote, urlparse

    source_url = str(reference.get("url") or "").strip()
    if not source_url:
        return None
    if source_url.startswith("data:image/"):
        try:
            header, payload = source_url.split(",", 1)
            raw = base64.b64decode(payload, validate=True)
            if len(raw) > 12_000_000:
                return None
            from PIL import Image
            image = Image.open(io.BytesIO(raw))
            image.load()
        except Exception:
            return None
    else:
        raw = None
        parsed = urlparse(source_url)
        marker = "/api/assets/file/"
        internal_asset_route = False
        if marker in parsed.path:
            object_path = unquote(parsed.path.split(marker, 1)[1])
            try:
                from modules.assets.service import minio_client, MINIO_BUCKET, API_PUBLIC_URL
                api_host = urlparse(API_PUBLIC_URL).hostname
                internal_asset_route = bool(api_host and parsed.hostname == api_host)
                if internal_asset_route and minio_client and object_path:
                    response = minio_client.get_object(MINIO_BUCKET, object_path)
                    try:
                        raw = response.read(12_000_001)
                    finally:
                        response.close()
                        response.release_conn()
            except Exception as exc:
                logger.info("[OpenClaw][image] internal reference read failed (%s)", type(exc).__name__)

        if internal_asset_route and raw is None:
            # Avoid a slow round-trip through Cloudflare back into our own API.
            return None
        if raw is None:
            try:
                import ipaddress
                import socket
                import requests
                if parsed.scheme != "https" or not parsed.hostname:
                    return None
                addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
                if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                    logger.info("[OpenClaw][image] skipped non-public reference host %s", parsed.hostname)
                    return None
                with requests.get(
                    source_url, timeout=(3.0, 10.0), stream=True, allow_redirects=False,
                    headers={"User-Agent": "Shopivell image reference fetcher"},
                ) as response:
                    response.raise_for_status()
                    chunks = []
                    size = 0
                    for chunk in response.iter_content(64 * 1024):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > 12_000_000:
                            return None
                        chunks.append(chunk)
                    raw = b"".join(chunks)
            except Exception as exc:
                logger.info("[OpenClaw][image] public reference fetch failed for %s (%s)",
                            parsed.netloc, type(exc).__name__)
                return None
        if not raw or len(raw) > 12_000_000:
            return None
        try:
            from PIL import Image
            image = Image.open(io.BytesIO(raw))
            image.load()
        except Exception:
            return None

    # Keep each attached reference small. This avoids API request size limits and
    # gives the vision model enough detail for brand and product recognition.
    image.thumbnail((1024, 1024))
    has_alpha = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
    buffer = io.BytesIO()
    if has_alpha:
        image.convert("RGBA").save(buffer, format="PNG", optimize=True)
        mime = "image/png"
    else:
        image.convert("RGB").save(buffer, format="JPEG", quality=82, optimize=True)
        mime = "image/jpeg"
    encoded = buffer.getvalue()
    if len(encoded) > 1_500_000:
        buffer = io.BytesIO()
        if has_alpha:
            from PIL import Image
            flat = Image.new("RGB", image.size, "white")
            flat.paste(image.convert("RGBA"), mask=image.convert("RGBA").getchannel("A"))
            flat.save(buffer, format="JPEG", quality=72, optimize=True)
            mime = "image/jpeg"
        else:
            image.convert("RGB").save(buffer, format="JPEG", quality=72, optimize=True)
        encoded = buffer.getvalue()
    if not encoded:
        return None
    return {**reference, "source_url": source_url,
            "url": f"data:{mime};base64,{base64.b64encode(encoded).decode('ascii')}"}


def _prepare_vision_references(references: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Inline up to four references concurrently, preserving prompt numbering."""
    if not references:
        return []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(4, len(references))) as pool:
        prepared = list(pool.map(_inline_reference_image, references[:4]))
    return [reference for reference in prepared if reference]


def _finish_image_direction(raw: Any, references: List[Dict[str, Any]]) -> Dict[str, Any]:
    direction = _validate_image_direction(raw, references)
    direction["reference_urls"] = [
        references[index - 1]["url"] for index in direction["reference_indices"]
        if 1 <= index <= len(references)
    ]
    return direction


def _image_direction_prompt(context: Dict[str, Any], references: List[Dict[str, Any]]) -> str:
    ref_lines = [f"{i}. {r.get('kind') or 'image'}" for i, r in enumerate(references, 1)]
    return (
        "## Business and brief\n"
        + _json_block(context)
        + "\n\n## Reference images available (use only these numbers)\n"
        + ("\n".join(ref_lines) if ref_lines else "none - the business has no usable images")
        + "\n\nWrite the art direction for one ad image for this business."
    )


def _validate_image_direction(raw: Any, references: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Strict check of one art-direction answer. Raises instead of guessing a prompt."""
    if not isinstance(raw, dict):
        raise gateway.output_error("image", "expected a JSON art-direction object")
    text = " ".join(str(raw.get("prompt") or "").split())
    if len(text) < 40:
        raise gateway.output_error("image", "the image prompt was empty or too thin to render")
    indices: List[int] = []
    if raw.get("use_reference_images") is not False:
        for item in raw.get("reference_numbers") or []:
            number = _num(item)
            if number is None or not number.is_integer():
                continue
            number = int(number)
            if 1 <= number <= len(references) and number not in indices:
                indices.append(number)
    return {
        "prompt": text,
        "reference_indices": indices,
        "reasoning": str(raw.get("reasoning") or "").strip(),
    }


def _is_codex_rate_limit(exc: HTTPException) -> bool:
    """Only reroute image direction when the gateway's Codex account is exhausted."""
    detail = str(exc.detail or "").lower()
    return exc.status_code in (429, 502) and (
        "rate_limit_error" in detail
        or "subscription usage limit" in detail
        or ("codex" in detail and "limit" in detail)
    )


def _is_gateway_internal_error(exc: HTTPException) -> bool:
    """Allow image direction to use the direct provider when OpenClaw itself 500s."""
    detail = str(exc.detail or "").lower()
    return exc.status_code == 502 and (
        "internal error" in detail
        or 'type":"api_error' in detail
        or "type': 'api_error" in detail
    )


def _direct_image_agent_json(system_prompt: str, user_text: str, expect: str,
                             images: Optional[List[str]] = None,
                             store_id: str = "") -> Any:
    """Run the same model-authored image-agent brief through a configured API key.

    This is deliberately limited to exhausted Codex gateway sessions. The normal
    OpenClaw ads-image agent remains primary, and the alternate provider receives
    the same system and business prompts rather than a hardcoded art direction.
    """
    openai_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not openai_key and not openrouter_key:
        raise HTTPException(
            status_code=503,
            detail="OpenClaw ads-image is unavailable, and no direct OpenAI or OpenRouter key is configured for fallback.",
        )

    content: Any = [{"type": "text", "text": user_text}]
    content.extend(
        {"type": "image_url", "image_url": {"url": url}}
        for url in (images or []) if url
    )
    model = (os.getenv("AD_IMAGE_DIRECTION_FALLBACK_MODEL") or "gpt-4o-mini").strip()
    try:
        if openai_key:
            from openai import OpenAI
            response = OpenAI(api_key=openai_key).chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
                response_format={"type": "json_object"},
                temperature=0.2,
                max_tokens=1600,
            )
            text = response.choices[0].message.content or ""
            usage = response.usage
            usage_model = model
            provider = "openai"
        else:
            import requests
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "HTTP-Referer": "https://shopivell.com",
                    "X-Title": "Shopivell Ads Image Direction",
                },
                json={
                    "model": os.getenv("OPENROUTER_AD_DIRECTION_MODEL", "openai/gpt-4o-mini"),
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": content},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.2,
                    "max_tokens": 1600,
                },
                timeout=180,
            )
            if response.status_code >= 400:
                raise RuntimeError(f"OpenRouter returned {response.status_code}: {response.text[:240]}")
            body = response.json()
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            usage = body.get("usage")
            usage_model = body.get("model") or os.getenv("OPENROUTER_AD_DIRECTION_MODEL", "openai/gpt-4o-mini")
            provider = "openrouter"
        try:
            from modules.openrouter.ai_usage_service import track_provider_usage
            usage_dict = usage if isinstance(usage, dict) else {
                "prompt_tokens": getattr(usage, "prompt_tokens", 0),
                "completion_tokens": getattr(usage, "completion_tokens", 0),
                "total_tokens": getattr(usage, "total_tokens", 0),
            }
            track_provider_usage(
                model=usage_model, usage=usage_dict, agent_name="openclaw:ads-image-direct",
                store_id=store_id or None, prompt_text=f"{system_prompt}\n{user_text}",
                completion_text=text, request_metadata={"provider": provider, "direct_image_agent": True},
            )
        except Exception as meter_exc:
            logger.warning("[OpenClaw][image] fallback usage tracking failed: %s", meter_exc)
        logger.warning("[OpenClaw][image] gateway unavailable; art direction used configured direct model fallback")
        return gateway._parse_json(text, "image", expect)
    except HTTPException:
        raise
    except Exception as fallback_exc:
        logger.exception("[OpenClaw][image] direct model fallback failed")
        raise HTTPException(
            status_code=502,
            detail=f"OpenClaw ads-image is unavailable; configured direct model fallback failed ({type(fallback_exc).__name__}).",
        ) from fallback_exc


async def _ask_image_json(session_key: str, system_prompt: str, user_text: str,
                          expect: str, timeout: float,
                          images: Optional[List[str]] = None,
                          store_id: str = "") -> Any:
    # Prefer the configured OpenAI key for image direction. OpenClaw remains a
    # fallback so a gateway outage does not block campaign creation.
    if (os.getenv("OPENAI_API_KEY") or "").strip():
        import asyncio
        try:
            return await asyncio.to_thread(
                _direct_image_agent_json, system_prompt, user_text, expect, images, store_id
            )
        except HTTPException as direct_exc:
            logger.warning("[OpenClaw][image] OpenAI-first direction failed; trying gateway: %s", direct_exc.detail)
    try:
        return await gateway.ask_json(
            "image", session_key, system_prompt, user_text,
            expect=expect, timeout=timeout, images=images, store_id=store_id,
        )
    except HTTPException as exc:
        if not (_is_codex_rate_limit(exc) or _is_gateway_internal_error(exc)):
            raise
        import asyncio
        return await asyncio.to_thread(
            _direct_image_agent_json, system_prompt, user_text, expect, images, store_id
        )


def _ask_image_json_sync(system_prompt: str, user_text: str, expect: str,
                         timeout: float, images: Optional[List[str]] = None,
                         store_id: str = "") -> Any:
    # Keep the synchronous asset/campaign path consistent with the async path:
    # OpenAI first, then OpenClaw, then the configured fallback provider.
    if (os.getenv("OPENAI_API_KEY") or "").strip():
        try:
            return _direct_image_agent_json(system_prompt, user_text, expect, images, store_id)
        except HTTPException as direct_exc:
            logger.warning("[OpenClaw][image] OpenAI-first direction failed; trying gateway: %s", direct_exc.detail)
    try:
        return gateway.ask_json_sync(
            "image", _session_key("image", store_id), system_prompt, user_text,
            expect=expect, timeout=timeout, images=images, store_id=store_id,
        )
    except HTTPException as exc:
        if not (_is_codex_rate_limit(exc) or _is_gateway_internal_error(exc)):
            raise
        return _direct_image_agent_json(system_prompt, user_text, expect, images, store_id)


async def art_direct_image(
    context: Dict[str, Any],
    references: Optional[List[Dict[str, Any]]] = None,
    store_id: str = "",
) -> Dict[str, Any]:
    """Ask the ads-image agent for one ad image's art direction.

    `references` are the business's real images, in order: [{"url", "kind"}, ...].
    Returns {"prompt": str, "reference_indices": [1-based ints], "reasoning": str}.
    If the gateway's Codex subscription is rate-limited, the same model prompt is
    sent to a configured direct provider; no local prompt template is substituted.
    """
    import asyncio
    references = await asyncio.to_thread(_prepare_vision_references, _clean_references(references))
    raw = await _ask_image_json(
        _session_key("image", store_id), IMAGE_AGENT_PROMPT,
        _image_direction_prompt(context, references), expect="object", timeout=180.0,
        images=[ref["url"] for ref in references],
        store_id=store_id,
    )
    return _finish_image_direction(raw, references)


def art_direct_image_sync(
    context: Dict[str, Any],
    references: Optional[List[Dict[str, Any]]] = None,
    store_id: str = "",
) -> Dict[str, Any]:
    """Blocking art direction for callers outside the event loop (assets/campaigns)."""
    references = _prepare_vision_references(_clean_references(references))
    raw = _ask_image_json_sync(
        IMAGE_AGENT_PROMPT, _image_direction_prompt(context, references), "object",
        timeout=180.0, images=[ref["url"] for ref in references], store_id=store_id,
    )
    return _finish_image_direction(raw, references)


def _image_set_inputs(
    variations: List[Dict[str, Any]],
    photos: Optional[List[Dict[str, Any]]],
    thumbnails: Optional[List[str]],
) -> tuple:
    variations = [v for v in (variations or []) if isinstance(v, dict) and isinstance(v.get("index"), int)]
    photos = [p for p in (photos or []) if isinstance(p, dict) and p.get("url")]
    thumbnails = [t for t in (thumbnails or []) if t][:len(photos)]
    return variations, photos, thumbnails


def _image_set_prompt(context: Dict[str, Any], variations: List[Dict[str, Any]],
                      photos: List[Dict[str, Any]]) -> str:
    photo_lines = [f"{i}. {p.get('kind') or 'website photo'}" for i, p in enumerate(photos, 1)]
    return (
        "## Business and campaign\n"
        + _json_block(context)
        + "\n\n## Copy variations needing an image\n"
        + _json_block(variations, limit=9000)
        + "\n\n## Candidate website references (attached in this order)\n"
        + ("\n".join(photo_lines) if photo_lines else "none")
        + "\n\nWrite one art direction per variation."
    )


def _validate_image_set(raw: Any, variations: List[Dict[str, Any]],
                        photos: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Strict check of a campaign's art directions: every variation or an error."""
    if not isinstance(raw, dict):
        raise gateway.output_error("image", "expected a JSON object of image prompts")
    wanted = [v["index"] for v in variations]
    out: Dict[int, Dict[str, Any]] = {}
    for item in raw.get("prompts") or []:
        if not isinstance(item, dict):
            continue
        number = _num(item.get("index"))
        if number is None or not number.is_integer():
            continue
        index = int(number)
        text = " ".join(str(item.get("prompt") or "").split())
        if index not in wanted or index in out or len(text) < 40:
            continue
        picked: List[str] = []
        for value in item.get("photos") or []:
            photo_number = _num(value)
            if photo_number is None or not photo_number.is_integer():
                continue
            photo_number = int(photo_number)
            if 1 <= photo_number <= len(photos):
                url = photos[photo_number - 1]["url"]
                if url not in picked:
                    picked.append(url)
        out[index] = {
            "prompt": text,
            "photo_urls": picked,
            # Homepage screenshots are art-direction context only and are never
            # allowed into the final image-renderer reference list.
            "use_screenshot": False,
        }
    missing = [i for i in wanted if i not in out]
    if missing:
        raise gateway.output_error(
            "image", f"no usable art direction for variation(s) {', '.join(map(str, missing))}"
        )
    return out


async def art_direct_image_set(
    context: Dict[str, Any],
    variations: List[Dict[str, Any]],
    photos: Optional[List[Dict[str, Any]]] = None,
    thumbnails: Optional[List[str]] = None,
    store_id: str = "",
) -> Dict[int, Dict[str, Any]]:
    """Art direction for every creative in one campaign, in a single agent turn.

    `photos` are the candidate photos the business's site actually publishes, in the
    same order as `thumbnails` (data URIs the agent can see). Returns
    {variation_index: {"prompt", "photo_urls", "use_screenshot"}}; every variation
    must get a prompt or the whole call fails, because a campaign that silently loses
    a creative is worse than a visible error.
    """
    variations, photos, thumbnails = _image_set_inputs(variations, photos, thumbnails)
    raw = await _ask_image_json(
        _session_key("image", store_id), IMAGE_SET_AGENT_PROMPT,
        _image_set_prompt(context, variations, photos), expect="object",
        timeout=240.0, images=thumbnails or None, store_id=store_id,
    )
    return _validate_image_set(raw, variations, photos)


def art_direct_image_set_sync(
    context: Dict[str, Any],
    variations: List[Dict[str, Any]],
    photos: Optional[List[Dict[str, Any]]] = None,
    thumbnails: Optional[List[str]] = None,
    store_id: str = "",
) -> Dict[int, Dict[str, Any]]:
    """Blocking variant for the campaign creative builder."""
    variations, photos, thumbnails = _image_set_inputs(variations, photos, thumbnails)
    raw = _ask_image_json_sync(
        IMAGE_SET_AGENT_PROMPT, _image_set_prompt(context, variations, photos), "object",
        timeout=240.0, images=thumbnails or None, store_id=store_id,
    )
    return _validate_image_set(raw, variations, photos)
