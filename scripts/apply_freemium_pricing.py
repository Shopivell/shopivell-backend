"""Apply the permanent free storefront and $49.99 paid pricing in an existing database.

Run once against the production database after deploying:

    python scripts/apply_freemium_pricing.py

The script is idempotent and does not delete stores, subscriptions, or payments.
"""

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal
from modules.payment.models import PackagePricing, StoreSubscription, SubscriptionPlan


FREE_FEATURES = {
    "storefront": True,
    "delivery": True,
    "pickup": True,
    "shopivell_branding": True,
    "max_products": 10,
    "max_orders": 50,
    "analytics": False,
    "custom_domain": False,
    "priority_support": False,
    "custom_branding": False,
}

FREE_LIMITS = {
    "api_calls_per_day": 100,
    "storage_mb": 100,
    "ai_calls": 0,
    "ai_tokens": 0,
}


def apply() -> None:
    db = SessionLocal()
    try:
        premium = db.query(PackagePricing).filter(
            PackagePricing.package_name == SubscriptionPlan.PREMIUM
        ).first()
        if premium:
            premium.monthly_price = 49.99
            premium.annual_price = 499.90
            premium.description = (
                "For growing businesses that want custom branding, AI marketing, "
                "and advanced store tools."
            )

        business = db.query(PackagePricing).filter(
            PackagePricing.package_name == SubscriptionPlan.BUSINESS
        ).first()
        if business:
            business.monthly_price = 49.99
            business.annual_price = 499.90

        free_plan = db.query(PackagePricing).filter(
            PackagePricing.package_name == SubscriptionPlan.FREE
        ).first()
        if free_plan:
            free_plan.description = (
                "A permanent free storefront with products, orders, pickup, "
                "and delivery basics."
            )

        updated = 0
        for subscription in db.query(StoreSubscription).filter(
            StoreSubscription.package_name == SubscriptionPlan.FREE
        ).all():
            subscription.trial_ends_at = None
            subscription.current_period_end = datetime(9999, 12, 31)
            existing = dict(subscription.enabled_features or {})
            existing.update(FREE_FEATURES)
            subscription.enabled_features = existing
            limits = dict(subscription.usage_limits or {})
            limits.update(FREE_LIMITS)
            subscription.usage_limits = limits
            updated += 1

        db.commit()
        print(f"Updated pricing and {updated} free storefront subscriptions.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    apply()
