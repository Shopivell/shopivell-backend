"""Server-side ContiPay checkout and payment-status helpers."""

import os
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException


SUPPORTED_CONTIPAY_METHODS = {
    "EcoCash", "OneMoney", "InnBucks", "Visa", "Mastercard", "ZIMSWITCH", "O'Mari",
}

CONTIPAY_PROVIDER_CODES = {
    "ecocash": "EC",
    "onemoney": "OM",
    "innbucks": "IB",
    "visa": "VA",
    "mastercard": "MA",
    "zimswitch": "ZS",
    "omari": "OC",
}

CONTIPAY_PROVIDER_NAMES = {
    "ecocash": "EcoCash",
    "onemoney": "OneMoney",
    "innbucks": "InnBucks",
    "visa": "VISA",
    "mastercard": "MasterCard",
    "zimswitch": "ZimSwitch",
    "omari": "Omari",
}


def contipay_client_configured() -> bool:
    base_url = os.getenv("CONTIPAY_BASE_URL", "").strip()
    return bool(
        base_url.startswith("https://")
        and os.getenv("CONTIPAY_AUTH_KEY", "").strip()
        and os.getenv("CONTIPAY_AUTH_SECRET", "").strip()
    )


def store_contipay_config(store: Any) -> tuple[Optional[int], list[str]]:
    methods = store.payment_methods if isinstance(store.payment_methods, dict) else {}
    config = methods.get("ContiPay") or methods.get("contipay") or {}
    fields = config.get("fields") or {} if isinstance(config, dict) else {}
    merchant_value = fields.get("merchant_id") or fields.get("merchantId") or fields.get("submerchant_id")
    try:
        merchant_id = int(str(merchant_value).strip()) if merchant_value else None
    except (TypeError, ValueError):
        merchant_id = None
    aliases = {name.lower().replace("'", ""): name for name in SUPPORTED_CONTIPAY_METHODS}
    selected = []
    for name, value in methods.items():
        canonical = aliases.get(name.lower().replace("'", ""))
        if canonical and isinstance(value, dict) and value.get("enabled"):
            selected.append(canonical)
    return merchant_id, selected


def store_contipay_enabled(store: Any) -> bool:
    methods = store.payment_methods if isinstance(store.payment_methods, dict) else {}
    config = methods.get("ContiPay") or methods.get("contipay") or {}
    merchant_id, selected = store_contipay_config(store)
    return bool(
        isinstance(config, dict)
        and config.get("enabled")
        and merchant_id
        and selected
        and contipay_client_configured()
    )


def _base_url() -> str:
    value = os.getenv("CONTIPAY_BASE_URL", "").strip().rstrip("/")
    if not value.startswith("https://"):
        raise HTTPException(status_code=503, detail="ContiPay payments are not configured")
    return value


def _credentials() -> tuple[str, str]:
    key = os.getenv("CONTIPAY_AUTH_KEY", "").strip()
    secret = os.getenv("CONTIPAY_AUTH_SECRET", "").strip()
    if not key or not secret:
        raise HTTPException(status_code=503, detail="ContiPay payments are not configured")
    return key, secret


async def contipay_request(method: str, path: str, *, params: Optional[dict] = None, payload: Optional[dict] = None) -> Dict[str, Any]:
    base_url = _base_url()
    credentials = _credentials()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=8.0), auth=credentials) as client:
            response = await client.request(
                method,
                f"{base_url}/{path.lstrip('/')}",
                params=params,
                json=payload,
                headers={"Accept": "application/json"},
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="ContiPay did not respond in time. Please try again.") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Could not connect to ContiPay. Please try again.") from exc

    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.is_success:
        detail = result.get("message") or result.get("detail") or "ContiPay rejected the request"
        raise HTTPException(status_code=502, detail=str(detail)[:300])
    if isinstance(result, list):
        return {"items": result}
    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="ContiPay returned an unexpected response")
    if str(result.get("status", "")).strip().lower() in {"error", "failed", "failure"}:
        detail = result.get("message") or "ContiPay rejected the request"
        raise HTTPException(status_code=502, detail=str(detail)[:300])
    return result


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _walk_dicts(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_dicts(nested)


def contipay_redirect_url(result: Dict[str, Any]) -> Optional[str]:
    for item in _walk_dicts(result):
        for key in ("redirectUrl", "redirectURL", "paymentUrl", "paymentURL", "checkoutUrl", "checkoutURL", "paymentLink", "url"):
            value = item.get(key)
            if isinstance(value, str) and value.startswith("https://"):
                return value
    return None


def contipay_provider_code(method: str) -> Optional[str]:
    return CONTIPAY_PROVIDER_CODES.get(method.lower().replace("'", "").strip())


def contipay_provider_name(method: str) -> Optional[str]:
    return CONTIPAY_PROVIDER_NAMES.get(method.lower().replace("'", "").strip())


def contipay_response_message(result: Dict[str, Any]) -> Optional[str]:
    for item in _walk_dicts(result):
        for key in ("paymentInstructions", "instructions", "instruction", "customerMessage", "message", "description"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:1000]
    return None


def contipay_payment_state(result: Dict[str, Any]) -> str:
    # Ignore an envelope-level "Success"; only an actual payment state can
    # move an order to paid.
    states = []
    codes = []
    for item in _walk_dicts(result):
        if "statusCode" in item:
            try:
                codes.append(int(item["statusCode"]))
            except (TypeError, ValueError):
                pass
        for key in ("paymentStatus", "transactionStatus", "status"):
            value = item.get(key)
            if isinstance(value, str):
                states.append(value.strip().lower())
    if 1 in codes or any(value in {"paid", "successful", "completed", "complete", "settled"} for value in states):
        return "paid"
    if any(code in {3, 4} for code in codes) or any(value in {"failed", "declined", "rejected", "cancelled", "canceled", "expired"} for value in states):
        return "failed"
    return "pending"
