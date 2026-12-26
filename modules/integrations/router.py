"""OAuth connections and store-scoped syncs for QuickBooks Online and Google Calendar."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from dependencies import CurrentUser, get_current_user
from modules.customers.models import Customer
from modules.integrations.models import IntegrationOAuthState, StoreIntegration
from modules.orders.models import CustomerOrder
from modules.social.models import SocialPost
from modules.stores.models import Store
from modules.users.models import StoreMember
from utils.jwt_auth import JWTConfig

logger = logging.getLogger(__name__)
integrations_router = APIRouter(prefix="/api/integrations", tags=["Store integrations"])

PROVIDERS = {"quickbooks", "google_calendar", "google_analytics"}
INTUIT_AUTH = "https://appcenter.intuit.com/connect/oauth2"
INTUIT_TOKEN = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
INTUIT_REVOKE = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"
GOOGLE_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
GOOGLE_ANALYTICS_ADMIN_API = "https://analyticsadmin.googleapis.com/v1alpha"
GOOGLE_ANALYTICS_DATA_API = "https://analyticsdata.googleapis.com/v1beta"
INTUIT_API_BASE = "https://sandbox-quickbooks.api.intuit.com" if os.getenv("QUICKBOOKS_ENVIRONMENT", "sandbox").lower() == "sandbox" else "https://quickbooks.api.intuit.com"


class OAuthUrlResponse(BaseModel):
    authorization_url: str
    provider: str
    store_id: str


class IntegrationStatus(BaseModel):
    provider: str
    configured: bool
    connected: bool
    account_name: str | None = None
    account_id: str | None = None
    property_id: str | None = None
    last_sync_at: datetime | None = None
    last_error: str | None = None


class SyncResult(BaseModel):
    provider: str
    created: int
    updated: int
    skipped: int
    failed: int
    message: str


class GoogleAnalyticsPropertySelection(BaseModel):
    property_id: str


def _google_provider(provider: str) -> bool:
    return provider in {"google_calendar", "google_analytics"}


def _client_id(provider: str) -> str:
    if provider == "quickbooks":
        return os.getenv("INTUIT_CLIENT_ID") or ""
    if provider == "google_analytics":
        return os.getenv("GOOGLE_ANALYTICS_CLIENT_ID") or os.getenv("GOOGLE_CALENDAR_CLIENT_ID") or ""
    return os.getenv("GOOGLE_CALENDAR_CLIENT_ID") or ""


def _client_secret(provider: str) -> str:
    if provider == "quickbooks":
        return os.getenv("INTUIT_CLIENT_SECRET") or ""
    if provider == "google_analytics":
        return os.getenv("GOOGLE_ANALYTICS_CLIENT_SECRET") or os.getenv("GOOGLE_CALENDAR_CLIENT_SECRET") or ""
    return os.getenv("GOOGLE_CALENDAR_CLIENT_SECRET") or ""


def _redirect_uri(provider: str) -> str:
    if provider == "quickbooks":
        configured = os.getenv("INTUIT_REDIRECT_URI")
    elif provider == "google_analytics":
        configured = os.getenv("GOOGLE_ANALYTICS_REDIRECT_URI")
    else:
        configured = os.getenv("GOOGLE_CALENDAR_REDIRECT_URI")
    if configured:
        return configured
    api_base = os.getenv("PUBLIC_API_URL", "https://api.shopivell.com").rstrip("/")
    return f"{api_base}/v1/api/integrations/oauth/{provider}/callback"


def _configured(provider: str) -> bool:
    return bool(_client_id(provider) and _client_secret(provider))


def _cipher() -> Fernet:
    key_material = os.getenv("INTEGRATION_TOKEN_ENCRYPTION_KEY") or JWTConfig.SECRET_KEY
    key = base64.urlsafe_b64encode(hashlib.sha256(key_material.encode("utf-8")).digest())
    return Fernet(key)


def _encrypt(value: str | None) -> str | None:
    return _cipher().encrypt(value.encode("utf-8")).decode("ascii") if value else None


def _decrypt(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise HTTPException(status_code=503, detail="Integration credentials could not be decrypted; check INTEGRATION_TOKEN_ENCRYPTION_KEY.") from exc


def _store_access(db: Session, store_id: UUID, user: CurrentUser) -> Store:
    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    if str(store.owner_id) == str(user.id) or str(user.role).lower() in {"admin", "superadmin"}:
        return store
    membership = db.query(StoreMember).filter(
        StoreMember.store_id == store_id,
        StoreMember.user_id == UUID(str(user.id)),
        StoreMember.is_active.is_(True),
    ).first()
    member_role = str(membership.role).lower() if membership else ""
    permissions = {str(value).lower() for value in (membership.permissions or [])} if membership else set()
    if not membership or (member_role not in {"owner", "admin"} and not permissions.intersection({"integrations", "manage_integrations", "manage_settings"})):
        raise HTTPException(status_code=403, detail="You do not have access to this store")
    return store


def _integration(db: Session, store_id: UUID, provider: str) -> StoreIntegration:
    row = db.query(StoreIntegration).filter(
        StoreIntegration.store_id == store_id,
        StoreIntegration.provider == provider,
        StoreIntegration.is_active.is_(True),
    ).first()
    if not row:
        raise HTTPException(status_code=409, detail=f"Connect {provider.replace('_', ' ')} before syncing")
    return row


def _token_payload(provider: str, payload: dict[str, Any], row: StoreIntegration, db: Session) -> None:
    expires_in = int(payload.get("expires_in") or 3600)
    row.access_token_encrypted = _encrypt(payload["access_token"])
    if payload.get("refresh_token"):
        row.refresh_token_encrypted = _encrypt(payload["refresh_token"])
    row.token_expires_at = datetime.utcnow() + timedelta(seconds=max(60, expires_in - 60))
    if provider == "quickbooks" and payload.get("x_refresh_token_expires_in"):
        row.sync_state = {**(row.sync_state or {}), "refresh_token_expires_at": (datetime.utcnow() + timedelta(seconds=int(payload["x_refresh_token_expires_in"]))).isoformat()}
    row.is_active = True
    row.updated_at = datetime.utcnow()
    db.commit()


async def _access_token(row: StoreIntegration, provider: str, db: Session) -> str:
    access = _decrypt(row.access_token_encrypted)
    if row.token_expires_at and row.token_expires_at > datetime.utcnow() + timedelta(seconds=90):
        return access or ""
    refresh = _decrypt(row.refresh_token_encrypted)
    if not refresh:
        raise HTTPException(status_code=409, detail="The connection needs to be authorized again")
    if provider == "quickbooks":
        data = {"grant_type": "refresh_token", "refresh_token": refresh}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(INTUIT_TOKEN, data=data, auth=(_client_id(provider), _client_secret(provider)), headers={"Accept": "application/json"})
    else:
        data = {"client_id": _client_id(provider), "client_secret": _client_secret(provider), "refresh_token": refresh, "grant_type": "refresh_token"}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(GOOGLE_TOKEN, data=data, headers={"Accept": "application/json"})
    if response.status_code >= 400:
        row.last_error = "OAuth refresh failed; reconnect this integration."
        db.commit()
        raise HTTPException(status_code=409, detail="The connection expired; reconnect this integration")
    payload = response.json()
    _token_payload(provider, payload, row, db)
    return _decrypt(row.access_token_encrypted) or ""


def _frontend_settings_url(provider: str, status: str, store_id: str | None = None, user_id: str | None = None) -> str:
    base = os.getenv("FRONTEND_URL", "https://shopivell.com").rstrip("/")
    params = {"tab": "integrations", "integration": provider, "integration_status": status}
    if store_id:
        params["store"] = store_id
    settings_path = f"/{user_id}/settings" if user_id else "/settings"
    return f"{base}{settings_path}?{urlencode(params)}"


@integrations_router.get("/stores/{store_id}", response_model=list[IntegrationStatus])
async def list_store_integrations(store_id: UUID, db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    _store_access(db, store_id, user)
    rows = {row.provider: row for row in db.query(StoreIntegration).filter(StoreIntegration.store_id == store_id, StoreIntegration.is_active.is_(True)).all()}
    return [IntegrationStatus(provider=provider, configured=_configured(provider), connected=provider in rows,
        account_name=rows[provider].external_account_name if provider in rows else None,
        account_id=rows[provider].external_account_id if provider in rows else None,
        property_id=(rows[provider].sync_state or {}).get("property_id") if provider in rows else None,
        last_sync_at=rows[provider].last_sync_at if provider in rows else None,
        last_error=rows[provider].last_error if provider in rows else None) for provider in sorted(PROVIDERS)]


@integrations_router.post("/stores/{store_id}/{provider}/connect", response_model=OAuthUrlResponse)
async def start_connection(store_id: UUID, provider: str, db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    _store_access(db, store_id, user)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unsupported integration")
    if not _configured(provider):
        raise HTTPException(status_code=503, detail=f"{provider.replace('_', ' ').title()} OAuth is not configured on this Shopivell deployment")
    raw_state = secrets.token_urlsafe(40)
    db.add(IntegrationOAuthState(state_hash=hashlib.sha256(raw_state.encode()).hexdigest(), store_id=store_id,
        user_id=UUID(str(user.id)), provider=provider, expires_at=datetime.utcnow() + timedelta(minutes=10)))
    db.commit()
    common = {"client_id": _client_id(provider), "redirect_uri": _redirect_uri(provider), "response_type": "code", "state": raw_state}
    if provider == "quickbooks":
        params = {**common, "scope": "openid profile email com.intuit.quickbooks.accounting"}
        url = f"{INTUIT_AUTH}?{urlencode(params)}"
    else:
        google_scope = ("https://www.googleapis.com/auth/analytics.readonly" if provider == "google_analytics"
                        else "https://www.googleapis.com/auth/calendar.events.owned")
        params = {**common, "scope": f"openid email {google_scope}",
            "access_type": "offline", "include_granted_scopes": "true", "prompt": "consent"}
        url = f"{GOOGLE_AUTH}?{urlencode(params)}"
    return OAuthUrlResponse(authorization_url=url, provider=provider, store_id=str(store_id))


@integrations_router.get("/oauth/{provider}/callback")
async def oauth_callback(provider: str, code: str | None = None, state: str | None = None, realmId: str | None = None,
                         error: str | None = None, db: Session = Depends(get_db)):
    if provider not in PROVIDERS or not state:
        return RedirectResponse(_frontend_settings_url(provider if provider in PROVIDERS else "", "error"))
    state_row = db.query(IntegrationOAuthState).filter(IntegrationOAuthState.state_hash == hashlib.sha256(state.encode()).hexdigest(),
        IntegrationOAuthState.provider == provider, IntegrationOAuthState.consumed_at.is_(None)).first()
    if not state_row or state_row.expires_at < datetime.utcnow():
        return RedirectResponse(_frontend_settings_url(provider, "expired"))
    state_row.consumed_at = datetime.utcnow()
    db.commit()
    store_id = str(state_row.store_id)
    if error or not code:
        return RedirectResponse(_frontend_settings_url(provider, "denied", store_id, str(state_row.user_id)))
    try:
        token_data = {"grant_type": "authorization_code", "code": code, "redirect_uri": _redirect_uri(provider)}
        async with httpx.AsyncClient(timeout=25) as client:
            if provider == "quickbooks":
                response = await client.post(INTUIT_TOKEN, data=token_data, auth=(_client_id(provider), _client_secret(provider)), headers={"Accept": "application/json"})
            else:
                response = await client.post(GOOGLE_TOKEN, data={**token_data, "client_id": _client_id(provider), "client_secret": _client_secret(provider)}, headers={"Accept": "application/json"})
        response.raise_for_status()
        tokens = response.json()
        external_id = realmId if provider == "quickbooks" else None
        account_name = None
        async with httpx.AsyncClient(timeout=20) as client:
            if provider == "quickbooks" and realmId:
                info = await client.get(f"{INTUIT_API_BASE}/v3/company/{realmId}/companyinfo/{realmId}", headers={"Authorization": f"Bearer {tokens['access_token']}", "Accept": "application/json"}, params={"minorversion": "75"})
                if info.is_success:
                    company = info.json().get("CompanyInfo", {})
                    account_name = company.get("CompanyName")
                    external_id = str(company.get("Id") or realmId)
            elif _google_provider(provider):
                identity = await client.get("https://openidconnect.googleapis.com/v1/userinfo", headers={"Authorization": f"Bearer {tokens['access_token']}"})
                if identity.is_success:
                    profile = identity.json()
                    external_id = profile.get("sub")
                    account_name = profile.get("email") or profile.get("name")
        row = db.query(StoreIntegration).filter(StoreIntegration.store_id == state_row.store_id, StoreIntegration.provider == provider).first()
        if not row:
            row = StoreIntegration(store_id=state_row.store_id, provider=provider, access_token_encrypted="", connected_by=state_row.user_id)
            db.add(row)
            db.flush()
        row.external_account_id = external_id
        row.external_account_name = account_name
        row.granted_scopes = str(tokens.get("scope", "")).split()
        row.last_error = None
        _token_payload(provider, tokens, row, db)
        return RedirectResponse(_frontend_settings_url(provider, "connected", store_id, str(state_row.user_id)))
    except Exception as exc:
        logger.warning("OAuth callback failed for provider=%s store=%s (%s)", provider, store_id, type(exc).__name__)
        db.rollback()
        return RedirectResponse(_frontend_settings_url(provider, "error", store_id, str(state_row.user_id)))


@integrations_router.delete("/stores/{store_id}/{provider}")
async def disconnect(store_id: UUID, provider: str, db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    _store_access(db, store_id, user)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unsupported integration")
    row = db.query(StoreIntegration).filter(StoreIntegration.store_id == store_id, StoreIntegration.provider == provider).first()
    if not row:
        return {"status": "disconnected"}
    access = _decrypt(row.access_token_encrypted)
    try:
        endpoint = INTUIT_REVOKE if provider == "quickbooks" else GOOGLE_REVOKE
        form_key = "token" if provider == "quickbooks" else "token"
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(endpoint, data={form_key: access}, auth=(_client_id(provider), _client_secret(provider)) if provider == "quickbooks" else None)
    except Exception:
        logger.info("Provider revoke failed while disconnecting provider=%s store=%s", provider, store_id)
    db.delete(row)
    db.commit()
    return {"status": "disconnected"}


@integrations_router.get("/stores/{store_id}/google_analytics/properties")
async def list_google_analytics_properties(store_id: UUID, db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    """List GA4 properties visible to this store's connected Google account."""
    _store_access(db, store_id, user)
    row = _integration(db, store_id, "google_analytics")
    token = await _access_token(row, "google_analytics", db)
    properties: list[dict[str, str]] = []
    page_token: str | None = None
    async with httpx.AsyncClient(timeout=25) as client:
        for _ in range(20):
            params: dict[str, Any] = {"pageSize": 200}
            if page_token:
                params["pageToken"] = page_token
            response = await client.get(f"{GOOGLE_ANALYTICS_ADMIN_API}/accountSummaries", headers={"Authorization": f"Bearer {token}"}, params=params)
            if response.status_code >= 400:
                logger.warning("GA4 property listing failed for store=%s status=%s", store_id, response.status_code)
                raise HTTPException(status_code=502, detail="Google Analytics could not list properties. Confirm the Analytics Admin API is enabled and this Google account can access the property.")
            payload = response.json()
            for account in payload.get("accountSummaries", []):
                for prop in account.get("propertySummaries", []):
                    raw_id = str(prop.get("property", "")).removeprefix("properties/")
                    if raw_id.isdigit():
                        properties.append({"property_id": raw_id, "display_name": str(prop.get("displayName") or raw_id),
                                           "account_name": str(account.get("displayName") or "Google Analytics account")})
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
    return {"properties": properties}


@integrations_router.put("/stores/{store_id}/google_analytics/property")
async def select_google_analytics_property(store_id: UUID, selection: GoogleAnalyticsPropertySelection,
                                           db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    _store_access(db, store_id, user)
    prop_id = selection.property_id.removeprefix("properties/").strip()
    if not prop_id.isdigit():
        raise HTTPException(status_code=422, detail="property_id must be a GA4 numeric property ID")
    row = _integration(db, store_id, "google_analytics")
    row.sync_state = {**(row.sync_state or {}), "property_id": prop_id}
    row.updated_at = datetime.utcnow()
    row.last_error = None
    db.commit()
    return {"provider": "google_analytics", "property_id": prop_id, "status": "selected"}


@integrations_router.get("/stores/{store_id}/google_analytics/report")
async def google_analytics_report(store_id: UUID, days: int = Query(default=30, ge=1, le=365),
                                  db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    """Fetch live aggregate and channel data from the selected GA4 property."""
    _store_access(db, store_id, user)
    row = _integration(db, store_id, "google_analytics")
    property_id = str((row.sync_state or {}).get("property_id") or "")
    if not property_id.isdigit():
        raise HTTPException(status_code=409, detail="Select a Google Analytics property for this store before loading reports")
    token = await _access_token(row, "google_analytics", db)
    body = {
        "dateRanges": [{"startDate": f"{days}daysAgo", "endDate": "today"}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": name} for name in ("sessions", "totalUsers", "screenPageViews", "eventCount", "ecommercePurchases", "totalRevenue")],
        "metricAggregations": ["TOTAL"],
        "limit": 20,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(f"{GOOGLE_ANALYTICS_DATA_API}/properties/{property_id}:runReport",
                                     headers={"Authorization": f"Bearer {token}"}, json=body)
    if response.status_code >= 400:
        logger.warning("GA4 report failed for store=%s property=%s status=%s", store_id, property_id, response.status_code)
        raise HTTPException(status_code=502, detail="Google Analytics could not return this report. Check property access and that the Google Analytics Data API is enabled.")
    payload = response.json()
    metric_names = [item.get("name", "") for item in payload.get("metricHeaders", [])]
    def metric_values(values: list[dict[str, Any]]) -> dict[str, float]:
        result: dict[str, float] = {}
        for name, item in zip(metric_names, values):
            try:
                result[name] = float(item.get("value", 0))
            except (TypeError, ValueError):
                result[name] = 0.0
        return result

    totals_rows = payload.get("totals", [])
    totals = metric_values(totals_rows[0].get("metricValues", [])) if totals_rows else {}
    channels = []
    for report_row in payload.get("rows", []):
        dimensions = report_row.get("dimensionValues", [])
        channels.append({"channel": dimensions[0].get("value", "Unassigned") if dimensions else "Unassigned",
                         "metrics": metric_values(report_row.get("metricValues", []))})
    return {"provider": "google_analytics", "property_id": property_id, "days": days,
            "start_date": f"{days}daysAgo", "end_date": "today", "metrics": totals, "channels": channels,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


async def _qbo_request(client: httpx.AsyncClient, method: str, url: str, token: str, **kwargs: Any) -> httpx.Response:
    headers = kwargs.pop("headers", {})
    return await client.request(method, url, headers={**headers, "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"}, **kwargs)


async def _qbo_customer(client: httpx.AsyncClient, token: str, realm: str, order: CustomerOrder) -> str:
    name = (order.customer_name or f"Shopivell customer {str(order.customer_id or order.id)[:8]}").strip()[:100]
    safe_name = name.replace("'", "\\'")
    query = f"select * from Customer where DisplayName = '{safe_name}' maxresults 1"
    response = await _qbo_request(client, "GET", f"{INTUIT_API_BASE}/v3/company/{realm}/query", token, params={"query": query, "minorversion": "75"})
    response.raise_for_status()
    customers = response.json().get("QueryResponse", {}).get("Customer", [])
    if customers:
        return str(customers[0]["Id"])
    payload: dict[str, Any] = {"DisplayName": name}
    if order.phone:
        payload["PrimaryPhone"] = {"FreeFormNumber": order.phone}
    if order.customer and order.customer.email:
        payload["PrimaryEmailAddr"] = {"Address": order.customer.email}
    created = await _qbo_request(client, "POST", f"{INTUIT_API_BASE}/v3/company/{realm}/customer", token, params={"minorversion": "75"}, json=payload)
    created.raise_for_status()
    return str(created.json()["Customer"]["Id"])


@integrations_router.post("/stores/{store_id}/quickbooks/sync-orders", response_model=SyncResult)
async def sync_paid_orders(store_id: UUID, limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    store = _store_access(db, store_id, user)
    row = _integration(db, store_id, "quickbooks")
    realm = row.external_account_id
    if not realm:
        raise HTTPException(status_code=409, detail="QuickBooks company id is missing; reconnect QuickBooks")
    token = await _access_token(row, "quickbooks", db)
    state = dict(row.sync_state or {})
    mapped = dict(state.get("sales_receipts", {}))
    all_paid_orders = db.query(CustomerOrder).filter(CustomerOrder.store_id == store_id, CustomerOrder.payment_status == "paid").order_by(CustomerOrder.order_date.asc()).all()
    orders = [order for order in all_paid_orders if str(order.id) not in mapped][:limit]
    created = skipped = failed = 0
    async with httpx.AsyncClient(timeout=30) as client:
        item_response = await _qbo_request(client, "GET", f"{INTUIT_API_BASE}/v3/company/{realm}/query", token,
            params={"query": "select * from Item where Active = true maxresults 100", "minorversion": "75"})
        item_response.raise_for_status()
        items = item_response.json().get("QueryResponse", {}).get("Item", [])
        item = next((candidate for candidate in items if candidate.get("Type") == "Service"), None)
        if not item:
            raise HTTPException(status_code=422, detail="QuickBooks needs an active Service item before sales can sync. Create one in QuickBooks, then retry.")
        for order in orders:
            key = str(order.id)
            try:
                customer_ref = await _qbo_customer(client, token, realm, order)
                amount = round(float(order.total_amount or 0), 2)
                if amount <= 0:
                    skipped += 1
                    continue
                doc_number = f"{str(store.id)[:5]}-{order.order_number}"[:21]
                existing_receipt = await _qbo_request(client, "GET", f"{INTUIT_API_BASE}/v3/company/{realm}/query", token,
                    params={"query": f"select * from SalesReceipt where DocNumber = '{doc_number}' maxresults 1", "minorversion": "75"})
                existing_receipt.raise_for_status()
                already_created = existing_receipt.json().get("QueryResponse", {}).get("SalesReceipt", [])
                if already_created:
                    mapped[key] = already_created[0].get("Id")
                    skipped += 1
                    continue
                receipt = {"CustomerRef": {"value": customer_ref}, "DocNumber": doc_number,
                    "TxnDate": (order.order_date or datetime.utcnow()).date().isoformat(), "CurrencyRef": {"value": store.currency or "USD"},
                    "PrivateNote": f"Imported from Shopivell order {order.order_number}", "Line": [{"Amount": amount,
                    "Description": f"{order.product_name or 'Shopivell order'} — {order.order_number}", "DetailType": "SalesItemLineDetail",
                    "SalesItemLineDetail": {"ItemRef": {"value": str(item["Id"])}}}]}
                response = await _qbo_request(client, "POST", f"{INTUIT_API_BASE}/v3/company/{realm}/salesreceipt", token, params={"minorversion": "75"}, json=receipt)
                if response.is_error:
                    logger.warning("QuickBooks sales receipt rejected for store=%s order=%s status=%s", store_id, order.order_number, response.status_code)
                    failed += 1
                    continue
                mapped[key] = response.json().get("SalesReceipt", {}).get("Id")
                created += 1
            except Exception as exc:
                logger.warning("QuickBooks sync failed for store=%s order=%s (%s)", store_id, order.order_number, type(exc).__name__)
                failed += 1
    row.sync_state = {**state, "sales_receipts": mapped}
    row.last_sync_at = datetime.utcnow()
    row.last_error = f"{failed} order(s) failed" if failed else None
    db.commit()
    return SyncResult(provider="quickbooks", created=created, updated=0, skipped=skipped, failed=failed,
        message=f"Sent {created} paid order(s) from {store.store_name} to QuickBooks.")


@integrations_router.post("/stores/{store_id}/google_calendar/sync-posts", response_model=SyncResult)
async def sync_scheduled_posts(store_id: UUID, limit: int = Query(default=100, ge=1, le=250), db: Session = Depends(get_db), user: CurrentUser = Depends(get_current_user)):
    store = _store_access(db, store_id, user)
    row = _integration(db, store_id, "google_calendar")
    token = await _access_token(row, "google_calendar", db)
    state = dict(row.sync_state or {})
    mappings = dict(state.get("calendar_events", {}))
    posts = db.query(SocialPost).filter(SocialPost.store_id == store_id, SocialPost.scheduled_for.isnot(None), SocialPost.status.notin_(["cancelled", "deleted"])).order_by(SocialPost.scheduled_for.asc()).limit(limit).all()
    created = updated = skipped = failed = 0
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=25) as client:
        for post in posts:
            post_id = str(post.id)
            start_at = post.scheduled_for
            if not start_at:
                skipped += 1
                continue
            try:
                store_timezone = ZoneInfo(store.timezone or "Africa/Harare")
            except ZoneInfoNotFoundError:
                store_timezone = timezone.utc
            if start_at.tzinfo is None:
                start_at = start_at.replace(tzinfo=store_timezone)
            title_text = (post.message or f"{post.platform.value.title()} post").splitlines()[0][:100]
            event = {"summary": f"{store.store_name}: {title_text}", "description": "Scheduled from Shopivell.\n\n" + (post.message or ""),
                "start": {"dateTime": start_at.isoformat(), "timeZone": str(store_timezone)}, "end": {"dateTime": (start_at + timedelta(minutes=30)).isoformat(), "timeZone": str(store_timezone)},
                "extendedProperties": {"private": {"shopivellStoreId": str(store_id), "shopivellPostId": post_id}}}
            event_id = mappings.get(post_id)
            if not event_id:
                try:
                    lookup = await client.get(f"{GOOGLE_CALENDAR_API}/calendars/primary/events", headers=headers,
                        params={"privateExtendedProperty": f"shopivellPostId={post_id}", "showDeleted": "false", "maxResults": 5})
                    if lookup.is_success:
                        existing_events = lookup.json().get("items", [])
                        if existing_events:
                            event_id = existing_events[0].get("id")
                except Exception:
                    pass
            url = f"{GOOGLE_CALENDAR_API}/calendars/primary/events" + (f"/{event_id}" if event_id else "")
            try:
                response = await client.request("PUT" if event_id else "POST", url, headers=headers, json=event)
                if response.status_code == 404 and event_id:
                    mappings.pop(post_id, None)
                    response = await client.post(f"{GOOGLE_CALENDAR_API}/calendars/primary/events", headers=headers, json=event)
                    event_id = None
                if response.is_error:
                    failed += 1
                    continue
                returned_id = response.json().get("id")
                if returned_id:
                    mappings[post_id] = returned_id
                if event_id:
                    updated += 1
                else:
                    created += 1
            except Exception as exc:
                logger.warning("Calendar sync failed for store=%s post=%s (%s)", store_id, post_id, type(exc).__name__)
                failed += 1
    row.sync_state = {**state, "calendar_events": mappings}
    row.last_sync_at = datetime.utcnow()
    row.last_error = f"{failed} post(s) failed" if failed else None
    db.commit()
    return SyncResult(provider="google_calendar", created=created, updated=updated, skipped=skipped, failed=failed,
        message=f"Synced scheduled {store.store_name} posts to Google Calendar.")
