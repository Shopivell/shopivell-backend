# modules/agent/credit_costs.py
"""The one place that says what each AI action costs, in wallet tokens.

Every charge (agent confirm cards, ad images, the ad pipeline, Brand DNA) reads its price
from here, so prices change in one edit and the UI/API can list them. The numbers are the
same ones that used to be hardcoded at each call site; changing a number here is a pricing
decision, not a code change.

Agent chat turns are the exception: they are metered by the real LLM tokens used.
"""

# action key -> tokens charged per use
ACTION_COSTS = {
    "ad_image": 12000,         # one generated brand ad image
    "ad_pipeline": 6000,       # scrape + research + angles + copy variations (several LLM calls)
    "brand_dna": 1500,         # Brand DNA generation for a store
    "create_campaign": 500,    # create a draft campaign
    "scrape_url": 0,           # plain lookups and page fetches are not AI usage, so they are never blocked
    "list_stores": 0,
    "list_campaigns": 0,
    "navigate": 0,
}

# Transparent planning allocation for the combined ad_pipeline charge. These
# values are estimates for forecasting only; the executor still charges the
# single 6,000-token ad_pipeline action and real provider usage is recorded in
# ai_usage_logs.
CAMPAIGN_ESTIMATE_COSTS = {
    "campaign_setup": ACTION_COSTS["create_campaign"],
    "brand_dna": ACTION_COSTS["brand_dna"],
    "market_research": 2_000,
    "ad_copy_and_angles": 4_000,
    "ad_image": ACTION_COSTS["ad_image"],
}


def campaign_cost_estimate(
    *,
    images: int = 1,
    include_brand_dna: bool = False,
    months: int = 1,
    refreshes_per_month: int = 0,
    refresh_images: int = 1,
    refresh_scope: str = "creative_only",
) -> dict:
    """Forecast wallet tokens for a campaign and its monthly refreshes.

    ``creative_only`` refreshes regenerate images only. ``copy_and_creative``
    refreshes rerun the combined research/copy pipeline and regenerate images.
    This is a forecast, not a second billing path.
    """
    images = max(1, min(int(images), 50))
    months = max(1, min(int(months), 36))
    refreshes_per_month = max(0, min(int(refreshes_per_month), 100))
    refresh_images = max(1, min(int(refresh_images), 50))
    scope = refresh_scope if refresh_scope in {"creative_only", "copy_and_creative"} else "creative_only"

    initial = {
        "campaign_setup": CAMPAIGN_ESTIMATE_COSTS["campaign_setup"],
        "brand_dna": CAMPAIGN_ESTIMATE_COSTS["brand_dna"] if include_brand_dna else 0,
        "market_research": CAMPAIGN_ESTIMATE_COSTS["market_research"],
        "ad_copy_and_angles": CAMPAIGN_ESTIMATE_COSTS["ad_copy_and_angles"],
        "ad_images": images * CAMPAIGN_ESTIMATE_COSTS["ad_image"],
    }
    refresh = {
        "market_research": CAMPAIGN_ESTIMATE_COSTS["market_research"] if scope == "copy_and_creative" else 0,
        "ad_copy_and_angles": CAMPAIGN_ESTIMATE_COSTS["ad_copy_and_angles"] if scope == "copy_and_creative" else 0,
        "ad_images": refresh_images * CAMPAIGN_ESTIMATE_COSTS["ad_image"],
    }
    initial_total = sum(initial.values())
    refresh_total = sum(refresh.values())
    recurring_total = refresh_total * refreshes_per_month
    return {
        "assumptions": {
            "images": images,
            "include_brand_dna": bool(include_brand_dna),
            "months": months,
            "refreshes_per_month": refreshes_per_month,
            "refresh_images": refresh_images,
            "refresh_scope": scope,
        },
        "initial_campaign": {**initial, "total": initial_total},
        "per_refresh": {**refresh, "total": refresh_total},
        "monthly_refresh_tokens": recurring_total,
        "estimated_total_tokens": initial_total + recurring_total * months,
        "note": "Forecast only. Actual provider tokens and costs are recorded in ai_usage_logs.",
    }

# agent tool name -> action key (a tool is a thin wrapper over an action)
TOOL_ACTIONS = {
    "show_ad_variations": "ad_pipeline",
    "generate_image": "ad_image",
    "create_campaign": "create_campaign",
    "scrape_url": "scrape_url",
    "list_stores": "list_stores",
    "list_campaigns": "list_campaigns",
    "navigate": "navigate",
}

# What an unlisted tool costs the agent's confirm flow.
DEFAULT_TOOL_COST = 250


def cost_of(action: str, default: int = 0) -> int:
    """Tokens for one use of `action`."""
    return int(ACTION_COSTS.get(action, default))


def tool_costs() -> dict:
    """Agent tool name -> tokens, derived from the action table."""
    return {tool: cost_of(action) for tool, action in TOOL_ACTIONS.items()}
