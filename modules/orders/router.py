from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session
from typing import Optional
import uuid
import re

from database import get_db
from dependencies import get_current_user, get_current_user_optional, CurrentUser
from modules.orders.models import CustomerOrder
from modules.orders.schemas import (
    CustomerOrderCreate,
    CustomerOrderListResponse,
    CustomerOrderResponse,
    CustomerOrderUpdate
)
from modules.stores.models import Store
from modules.products.models import Product
from modules.customers.models import Customer, CustomerSegment, CustomerSegmentMembership, StorefrontCustomerActivity
from sqlalchemy import func
from datetime import datetime
from utils.cache import cache

from pydantic import BaseModel, Field
import logging

logger = logging.getLogger(__name__)


def _assign_storefront_segment(db: Session, store_id: uuid.UUID, customer: Customer, name: str, segment_type: str, description: str):
    """Create a store-owned behavioral segment on demand and idempotently add a shopper."""
    segment = db.query(CustomerSegment).filter(
        CustomerSegment.store_id == store_id,
        CustomerSegment.name == name,
    ).first()
    if not segment:
        segment = CustomerSegment(
            store_id=store_id, name=name, type=segment_type, description=description,
            criteria=description, created_by="storefront", is_active=True,
        )
        db.add(segment)
        db.flush()
        if name in {"Customers who have purchased at least once", "Repeat Buyers"}:
            from sqlalchemy import func as sql_func
            history = db.query(
                CustomerOrder.customer_id,
                sql_func.count(CustomerOrder.id).label("order_count"),
            ).filter(
                CustomerOrder.store_id == store_id,
                CustomerOrder.customer_id.isnot(None),
            ).group_by(CustomerOrder.customer_id)
            if name == "Repeat Buyers":
                history = history.having(sql_func.count(CustomerOrder.id) >= 2)
            for (past_customer_id, _) in history.all():
                db.add(CustomerSegmentMembership(customer_id=past_customer_id, segment_id=segment.id))
            db.flush()
    membership = db.query(CustomerSegmentMembership).filter(
        CustomerSegmentMembership.customer_id == customer.id,
        CustomerSegmentMembership.segment_id == segment.id,
    ).first()
    if not membership:
        db.add(CustomerSegmentMembership(customer_id=customer.id, segment_id=segment.id))
    segment.customer_count = db.query(CustomerSegmentMembership).filter(
        CustomerSegmentMembership.segment_id == segment.id,
    ).count()
    segment.last_activity = datetime.utcnow()
    segment.updated_at = datetime.utcnow()
    return segment


def _remove_storefront_segment_membership(db: Session, store_id: uuid.UUID, customer: Customer, name: str):
    segment = db.query(CustomerSegment).filter(
        CustomerSegment.store_id == store_id,
        CustomerSegment.name == name,
    ).first()
    if not segment:
        return
    db.query(CustomerSegmentMembership).filter(
        CustomerSegmentMembership.customer_id == customer.id,
        CustomerSegmentMembership.segment_id == segment.id,
    ).delete(synchronize_session=False)
    segment.customer_count = db.query(CustomerSegmentMembership).filter(
        CustomerSegmentMembership.segment_id == segment.id,
    ).count()
    segment.last_activity = datetime.utcnow()
    segment.updated_at = datetime.utcnow()

async def _authorize_order_request(request: Request, db: Session = Depends(get_db),
                                   current_user=Depends(get_current_user_optional)):
    # The customer checkout form must be able to create an unpaid order.
    path = request.url.path.rstrip('/')
    if request.method == 'POST' and path.endswith((
        '/orders/public',
        '/orders/public/paynow',
        '/orders/public/paynow/callback',
        '/orders/public/contipay',
        '/orders/public/contipay/callback',
        '/orders/public-activity',
    )):
        return
    if request.method == 'GET' and any(f'/orders/public/{provider}/status/' in path for provider in ('paynow', 'contipay')):
        return
    if not current_user:
        raise HTTPException(status_code=401, detail='Not authenticated')
    order_id = request.path_params.get('order_id')
    if order_id:
        try:
            order = db.query(CustomerOrder).filter(CustomerOrder.id == uuid.UUID(str(order_id))).first()
        except ValueError:
            order = None
        if not order:
            raise HTTPException(status_code=404, detail='Order not found')
        store_id = order.store_id
    else:
        store_id = request.path_params.get('store_id') or request.query_params.get('store_id')
        if not store_id and request.method == 'POST':
            try:
                store_id = (await request.json()).get('store_id')
            except (ValueError, AttributeError):
                pass
    if not store_id:
        raise HTTPException(status_code=403, detail='Store could not be determined')
    from modules.users.access import require_store_capability
    require_store_capability(db, current_user, store_id, 'orders')


order_router = APIRouter(prefix="/api/orders", tags=["orders"],
                         dependencies=[Depends(_authorize_order_request)])


def _auto_create_delivery(db: Session, order: CustomerOrder, delivery_address: str, delivery_city: str = None):
    """Auto-create a Delivery record linked to an order."""
    try:
        from modules.delivery.models import Delivery, DeliveryTracking

        # Build full address
        full_address = delivery_address
        if delivery_city:
            full_address = f"{delivery_address}, {delivery_city}"

        # Get store info for pickup address
        store = db.query(Store).filter(Store.id == order.store_id).first()
        pickup_addr = None
        if store:
            parts = [p for p in [store.store_address, store.store_city, store.store_country] if p]
            pickup_addr = ", ".join(parts) if parts else None

        delivery = Delivery(
            store_id=order.store_id,
            order_id=order.id,
            customer_name=order.customer_name,
            customer_phone=order.phone,
            delivery_address=full_address,
            pickup_address=pickup_addr or "Store pickup",
            package_description=order.product_name,
            status="pending",
        )
        db.add(delivery)
        db.flush()  # get the ID and tracking_number

        # Create initial tracking event
        tracking_event = DeliveryTracking(
            delivery_id=delivery.id,
            status="pending",
            location="Order placed",
            notes=f"Order {order.order_number} - delivery created automatically",
        )
        db.add(tracking_event)
        db.commit()
        db.refresh(delivery)

        # Update order with tracking number
        order.tracking_info = f"Tracking: {delivery.tracking_number}"
        db.commit()

        logger.info(f"Auto-created delivery {delivery.tracking_number} for order {order.order_number}")
        return delivery

    except Exception as e:
        logger.warning(f"Auto-delivery creation failed (non-critical): {e}")
        # Don't fail the order if delivery creation fails
        return None


# ============ Public Schemas ============

class PublicOrderItem(BaseModel):
    product_id: uuid.UUID
    product_name: str
    quantity: int = Field(ge=1)
    price: float = Field(ge=0)
    image: Optional[str] = None

class PublicOrderCreate(BaseModel):
    store_id: uuid.UUID
    customer_name: str
    phone: str
    email: Optional[str] = None
    items: list[PublicOrderItem]
    delivery_method: str = "delivery"  # "delivery" or "pickup"
    delivery_address: Optional[str] = None
    delivery_city: Optional[str] = None
    billing_address: Optional[str] = None
    billing_city: Optional[str] = None
    delivery_fee: float = 0
    discount_code: Optional[str] = None
    discount_amount: float = 0
    special_request: Optional[str] = None
    payment_provider: Optional[str] = Field(default=None, max_length=40)
    payment_national_id: Optional[str] = Field(default=None, max_length=40)
    payment_account_number: Optional[str] = Field(default=None, max_length=40)
    payment_card_expiry: Optional[str] = Field(default=None, max_length=10)
    payment_card_cvv: Optional[str] = Field(default=None, max_length=4)

class PublicCustomerActivity(BaseModel):
    store_id: uuid.UUID
    event: str = Field(pattern='^(checkout_started|cart_abandoned|signup|signin)$')
    email: str = Field(min_length=3, max_length=255)
    customer_name: Optional[str] = Field(default=None, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=50)


def _upsert_storefront_customer(db: Session, store_id: uuid.UUID, name: str, email: Optional[str], phone: Optional[str], customer_type: str, update_customer_type: bool = True):
    """Attach public storefront activity to a customer scoped to the same store."""
    normalized_email = email.strip().lower() if email and email.strip() else None
    normalized_phone = phone.strip() if phone and phone.strip() else None
    if not normalized_email and not normalized_phone:
        return None
    customer_query = db.query(Customer).filter(Customer.store_id == store_id)
    if normalized_email:
        customer_query = customer_query.filter(func.lower(Customer.email) == normalized_email)
    else:
        customer_query = customer_query.filter(Customer.phone == normalized_phone)
    customer = customer_query.first()
    first, _, last = (name or (normalized_email or normalized_phone or "Shopper").split('@')[0]).strip().partition(' ')
    if not customer:
        customer = Customer(
            store_id=store_id,
            first_name=first[:100] or 'Shopper',
            last_name=last[:100] or 'Shopper',
            email=normalized_email,
            phone=normalized_phone,
            customer_type=customer_type,
            status='active',
            last_activity=datetime.utcnow(),
        )
        db.add(customer)
    else:
        if normalized_phone and not customer.phone:
            customer.phone = normalized_phone
        if normalized_email and not customer.email:
            customer.email = normalized_email
        if name and first:
            customer.first_name = first[:100]
            if last:
                customer.last_name = last[:100]
        if update_customer_type:
            customer.customer_type = customer_type
        customer.last_activity = datetime.utcnow()
        customer.updated_at = datetime.utcnow()
    db.flush()
    cache.invalidate_pattern("cust:*")
    return customer


def generate_order_number(db: Session, store_id: uuid.UUID) -> str:
    """Generate a unique order number for the store"""
    import random
    import string

    while True:
        # Format: ORD-XXXXX (5 random alphanumeric)
        suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=5))
        order_number = f"ORD-{suffix}"

        # Check if exists for this store
        existing = db.query(CustomerOrder).filter(
            CustomerOrder.store_id == store_id,
            CustomerOrder.order_number == order_number
        ).first()

        if not existing:
            return order_number


# GET all orders for the authenticated user's store
@order_router.get("/", response_model=CustomerOrderListResponse)
async def get_orders(
    store_id: uuid.UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    status: Optional[str] = None,
    customer_id: Optional[uuid.UUID] = None,
    payment_status: Optional[str] = None,
    delivery_status: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    try:
        # Build query with store filter
        query = db.query(CustomerOrder).filter(CustomerOrder.store_id == store_id)

        if status:
            query = query.filter(CustomerOrder.status == status)
        if customer_id:
            query = query.filter(CustomerOrder.customer_id == customer_id)
        if payment_status:
            query = query.filter(CustomerOrder.payment_status == payment_status)
        if delivery_status:
            query = query.filter(CustomerOrder.delivery_status == delivery_status)

        # Order by newest first
        query = query.order_by(CustomerOrder.order_date.desc())

        # Get total count
        total = query.count()

        # Apply pagination
        orders = query.offset(skip).limit(limit).all()

        return CustomerOrderListResponse(
            orders=orders,
            total=total,
            page=skip // limit + 1 if limit > 0 else 1,
            size=len(orders)
        )

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error fetching orders: {str(e)}"
        )


class SendInvoiceRequest(BaseModel):
    email: str


# SEND invoice via email
@order_router.post("/{order_id}/send-invoice")
async def send_invoice_email(
    order_id: uuid.UUID,
    payload: SendInvoiceRequest,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    store = db.query(Store).filter(Store.id == order.store_id).first()
    store_name = store.store_name if store else "Shopivell"
    store_email = store.store_email if store else ""
    store_phone = store.store_phone if store else ""
    store_address_parts = []
    if store:
        for p in [store.store_address, store.store_city, store.store_country]:
            if p:
                store_address_parts.append(p)
    store_address = ", ".join(store_address_parts) or ""
    currency = getattr(store, 'currency', 'USD') or 'USD'

    qty = order.quantity or 1
    unit_price = order.total_amount / qty if qty else order.total_amount
    product = order.product_name or "Product"
    order_num = order.order_number or str(order.id)[:8]
    order_date = order.order_date.strftime("%B %d, %Y") if order.order_date else ""
    payment_method = (order.payment_method or "").replace("_", " ").title()

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:auto;border:1px solid #e0e0e0;border-radius:8px;overflow:hidden;">
      <div style="background:#f8f9fa;padding:24px 32px;border-bottom:1px solid #e0e0e0;">
        <h2 style="margin:0;color:#333;">{store_name}</h2>
        <p style="margin:4px 0 0;color:#888;font-size:13px;">{store_address}</p>
        <p style="margin:2px 0 0;color:#888;font-size:13px;">{store_email}{'  |  ' + store_phone if store_phone else ''}</p>
      </div>
      <div style="padding:24px 32px;">
        <h1 style="font-size:22px;color:#333;margin:0 0 4px;">INVOICE</h1>
        <p style="color:#888;font-size:13px;margin:0;">Invoice #: {order_num} &nbsp;&bull;&nbsp; Date: {order_date}</p>
        <div style="margin:20px 0;padding:16px;background:#f8f9fa;border-radius:6px;">
          <p style="margin:0;font-size:12px;color:#888;text-transform:uppercase;">Bill To</p>
          <p style="margin:4px 0 0;font-size:15px;color:#333;font-weight:600;">{order.customer_name}</p>
          {'<p style="margin:2px 0 0;color:#666;font-size:13px;">' + order.phone + '</p>' if order.phone else ''}
        </div>
        <table style="width:100%;border-collapse:collapse;margin:16px 0;">
          <thead>
            <tr style="background:#f0f0f0;">
              <th style="text-align:left;padding:10px;font-size:12px;color:#666;text-transform:uppercase;">Item</th>
              <th style="text-align:center;padding:10px;font-size:12px;color:#666;text-transform:uppercase;">Qty</th>
              <th style="text-align:right;padding:10px;font-size:12px;color:#666;text-transform:uppercase;">Price</th>
              <th style="text-align:right;padding:10px;font-size:12px;color:#666;text-transform:uppercase;">Total</th>
            </tr>
          </thead>
          <tbody>
            <tr style="border-bottom:1px solid #eee;">
              <td style="padding:12px 10px;font-size:14px;color:#333;">{product}</td>
              <td style="padding:12px 10px;text-align:center;font-size:14px;color:#333;">{qty}</td>
              <td style="padding:12px 10px;text-align:right;font-size:14px;color:#333;">${unit_price:.2f}</td>
              <td style="padding:12px 10px;text-align:right;font-size:14px;color:#333;">${order.total_amount:.2f}</td>
            </tr>
          </tbody>
        </table>
        <div style="text-align:right;margin:8px 0 16px;">
          <p style="margin:0;font-size:14px;color:#666;">Subtotal: <strong>${order.total_amount:.2f}</strong></p>
          <p style="margin:4px 0 0;font-size:18px;color:#333;font-weight:700;">Total: ${order.total_amount:.2f}</p>
        </div>
        <div style="border-top:1px solid #e0e0e0;padding-top:16px;display:flex;justify-content:space-between;align-items:center;">
          <p style="margin:0;font-size:13px;color:#666;">Payment: {payment_method}</p>
          <span style="background:#22c55e;color:white;padding:4px 14px;border-radius:4px;font-weight:700;font-size:13px;">PAID</span>
        </div>
      </div>
      <div style="background:#f8f9fa;padding:16px 32px;text-align:center;border-top:1px solid #e0e0e0;">
        <p style="margin:0;color:#888;font-size:13px;font-style:italic;">Thank you for your business!</p>
        <p style="margin:4px 0 0;color:#aaa;font-size:12px;">{store_name}</p>
      </div>
    </div>
    """

    try:
        from utils.Verification_Codes_Services import VerificationCodeService
        sent = VerificationCodeService.send_email(
            to_email=payload.email,
            subject=f"Invoice #{order_num} from {store_name}",
            body=html,
            content_type='html'
        )
        if not sent:
            raise HTTPException(status_code=500, detail="Failed to send email")
        return {"message": f"Invoice sent to {payload.email}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Email error: {str(e)}")


# GET single order by ID
@order_router.get("/{order_id}", response_model=CustomerOrderResponse)
async def get_order(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    return order


# GET order by order number
@order_router.get("/number/{order_number}", response_model=CustomerOrderResponse)
async def get_order_by_number(
    order_number: str,
    store_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    order = db.query(CustomerOrder).filter(
        CustomerOrder.store_id == store_id,
        CustomerOrder.order_number == order_number
    ).first()

    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    return order


# CREATE order
@order_router.post("/", response_model=CustomerOrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    order_data: CustomerOrderCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    try:
        # Convert to dict
        order_dict = order_data.model_dump()

        # Extract WhatsApp marketing opt-in (not a CustomerOrder column —
        # recorded against the store's WhatsApp account after order creation)
        whatsapp_opt_in = order_dict.pop('whatsapp_marketing_opt_in', False)

        # Extract delivery fields and append to customer_profile notes
        delivery_address = order_dict.pop('delivery_address', None)
        delivery_city = order_dict.pop('delivery_city', None)
        if delivery_address or delivery_city:
            notes_parts = []
            if order_dict.get('customer_profile'):
                notes_parts.append(order_dict['customer_profile'])
            if delivery_address:
                notes_parts.append(f"Address: {delivery_address}")
            if delivery_city:
                notes_parts.append(f"City: {delivery_city}")
            order_dict['customer_profile'] = "\n".join(notes_parts)

        # Generate order number if not provided
        if not order_dict.get('order_number'):
            order_dict['order_number'] = generate_order_number(db, order_data.store_id)
        else:
            # Check if order number already exists for this store
            existing = db.query(CustomerOrder).filter(
                CustomerOrder.store_id == order_data.store_id,
                CustomerOrder.order_number == order_data.order_number
            ).first()

            if existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Order number already exists for this store"
                )

        # Set default status if not provided
        if not order_dict.get('status'):
            order_dict['status'] = 'pending'

        if not order_dict.get('payment_status'):
            order_dict['payment_status'] = 'unpaid'

        if not order_dict.get('delivery_status'):
            order_dict['delivery_status'] = 'pending'

        # Create order
        db_order = CustomerOrder(**order_dict)
        db.add(db_order)
        if db_order.payment_status == 'paid':
            from modules.customers.paid_order import link_paid_order_customer
            link_paid_order_customer(db, db_order)
        db.commit()
        db.refresh(db_order)

        # Auto-create delivery if address was provided
        if delivery_address and db_order.delivery_status != "pickup":
            _auto_create_delivery(db, db_order, delivery_address, delivery_city)
            db.refresh(db_order)

        # Record WhatsApp marketing opt-in against the store's WhatsApp account
        # (explicit checkout consent — required before any marketing messages)
        if whatsapp_opt_in and db_order.phone:
            try:
                from modules.whatsapp.models import WhatsAppAccount
                from modules.whatsapp import consent as wa_consent

                wa_account = db.query(WhatsAppAccount).filter(
                    WhatsAppAccount.store_id == db_order.store_id
                ).first()
                if wa_account:
                    wa_consent.record_opt_in(
                        db, wa_account.id, db_order.phone, source="checkout"
                    )
            except Exception as opt_err:
                # Never fail order creation over consent bookkeeping
                logger.error(f"Failed to record WhatsApp opt-in: {opt_err}")

        return db_order

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creating order: {str(e)}"
        )


# UPDATE order
@order_router.put("/{order_id}", response_model=CustomerOrderResponse)
async def update_order(
    order_id: uuid.UUID,
    order_data: CustomerOrderUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    db_order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()

    if not db_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # Update fields
    update_data = order_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(db_order, field, value)

    if db_order.payment_status == 'paid':
        from modules.customers.paid_order import link_paid_order_customer
        link_paid_order_customer(db, db_order)
    db.commit()
    db.refresh(db_order)

    return db_order


# UPDATE order status (quick status update)
@order_router.patch("/{order_id}/status", response_model=CustomerOrderResponse)
async def update_order_status(
    order_id: uuid.UUID,
    status_update: dict,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    db_order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()

    if not db_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # Update status fields
    if 'status' in status_update:
        db_order.status = status_update['status']
    if 'payment_status' in status_update:
        db_order.payment_status = status_update['payment_status']
    if 'delivery_status' in status_update:
        db_order.delivery_status = status_update['delivery_status']
    if 'tracking_info' in status_update:
        db_order.tracking_info = status_update['tracking_info']

    if db_order.payment_status == 'paid':
        from modules.customers.paid_order import link_paid_order_customer
        link_paid_order_customer(db, db_order)
    db.commit()
    db.refresh(db_order)

    return db_order


# DELETE order
@order_router.delete("/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_order(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user)
):
    db_order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()

    if not db_order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    db.delete(db_order)
    db.commit()

    return None


# ============ Public Endpoints (no auth) ============

@order_router.get("/public/list", response_model=CustomerOrderListResponse)
async def get_public_orders(
    store_id: uuid.UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    status_filter: Optional[str] = Query(None, alias="status"),
    db: Session = Depends(get_db),
):
    """List orders for a store (public, no auth required)."""
    try:
        query = db.query(CustomerOrder).filter(CustomerOrder.store_id == store_id)
        if status_filter:
            query = query.filter(CustomerOrder.status == status_filter)
        total = query.count()
        orders = query.order_by(CustomerOrder.created_at.desc()).offset(skip).limit(limit).all()
        return {"orders": orders, "total": total, "page": skip // limit + 1, "size": limit}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@order_router.get("/public/{order_id}", response_model=CustomerOrderResponse)
async def get_public_order(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
):
    """Get a single order by ID (public, no auth required)."""
    order = db.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@order_router.post("/public-activity", status_code=status.HTTP_202_ACCEPTED)
async def record_public_customer_activity(
    activity: PublicCustomerActivity,
    db: Session = Depends(get_db),
    current_user: Optional[CurrentUser] = Depends(get_current_user_optional),
):
    """Record shopper identity and activity on the customer record for this store."""
    store = db.query(Store).filter(Store.id == activity.store_id, Store.is_setup_completed.is_(True)).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    if activity.event in {"signup", "signin"}:
        if not current_user:
            raise HTTPException(status_code=401, detail="Sign in is required to attribute this activity")
        if current_user.email.strip().lower() != activity.email.strip().lower():
            raise HTTPException(status_code=403, detail="Activity email does not match the signed-in account")
    customer_type = {
        "cart_abandoned": "abandoned_cart",
        "checkout_started": "checkout_started",
        "signup": "registered_shopper",
        "signin": "registered_shopper",
    }[activity.event]
    try:
        customer = _upsert_storefront_customer(
            db, activity.store_id, activity.customer_name or "", activity.email, activity.phone,
            customer_type, update_customer_type=activity.event not in {"signup", "signin"},
        )
        if customer:
            db.add(StorefrontCustomerActivity(
                store_id=store.id,
                customer_id=customer.id,
                activity_type=activity.event,
            ))
            if activity.event == "cart_abandoned":
                _assign_storefront_segment(
                    db, store.id, customer, "Cart Abandoners", "cart_behavior",
                    "Shoppers who began checkout but did not complete an order.",
                )
            elif activity.event in {"signup", "signin"}:
                _assign_storefront_segment(
                    db, store.id, customer, "Registered Shoppers", "engagement",
                    "Shoppers who created an account or signed in at this store.",
                )
        db.commit()
        return {"recorded": True}
    except Exception:
        db.rollback()
        logger.exception("Unable to record storefront customer activity")
        raise HTTPException(status_code=500, detail="Could not record customer activity")


@order_router.post("/public", response_model=CustomerOrderResponse, status_code=status.HTTP_201_CREATED)
async def create_public_order(
    order_data: PublicOrderCreate,
    db: Session = Depends(get_db),
):
    """Create an order from the public order form (no auth required)."""
    try:
        store = db.query(Store).filter(Store.id == order_data.store_id).first()
        if not store or not store.is_setup_completed:
            raise HTTPException(status_code=404, detail="Store not found")
        if not order_data.items:
            raise HTTPException(status_code=400, detail="Add at least one product before placing your order")
        if order_data.delivery_method not in ("delivery", "pickup"):
            raise HTTPException(status_code=400, detail="Choose delivery or pickup")
        if order_data.delivery_method == "delivery":
            if not store.delivery_enabled:
                raise HTTPException(status_code=400, detail="This store does not offer delivery")
            if not (order_data.delivery_address or "").strip():
                raise HTTPException(status_code=400, detail="Enter a delivery address")
        elif not store.pickup_enabled:
            raise HTTPException(status_code=400, detail="This store does not offer pickup")

        # Product titles, availability, images, and prices come from the store's
        # catalog. Never trust prices submitted by a public browser checkout.
        verified_items = []
        for item in order_data.items:
            product = (
                db.query(Product)
                .filter(
                    Product.id == item.product_id,
                    Product.store_id == store.id,
                    Product.status == "Active",
                )
                .first()
            )
            if not product:
                raise HTTPException(status_code=400, detail=f"{item.product_name} is no longer available")
            if product.in_stock is False:
                raise HTTPException(status_code=409, detail=f"{product.title} is out of stock")
            if product.inventory_tracked and (product.available or 0) < item.quantity:
                raise HTTPException(status_code=409, detail=f"There is not enough stock for {product.title}")
            verified_items.append((product, item.quantity))

        product_names = ", ".join(f"{product.title} x{quantity}" for product, quantity in verified_items)
        items_total = sum(float(product.price or 0) * quantity for product, quantity in verified_items)
        if order_data.delivery_method == "delivery" and items_total <= 10:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Delivery is available for orders over $10. Add more products or choose store pickup.",
            )
        if order_data.delivery_method == "delivery":
            fee_text = re.sub(r"[^0-9.]", "", store.delivery_fee or "0")
            delivery_fee = float(fee_text or 0)
        else:
            delivery_fee = 0.0
        # Public checkout does not apply browser-supplied discounts. Coupon
        # redemption must be validated against the store's coupon records first.
        discount_amount = 0.0
        total_amount = round(items_total + delivery_fee - discount_amount, 2)

        order_number = generate_order_number(db, order_data.store_id)

        # Build notes from special request + delivery info
        notes_parts = []
        notes_parts.append(f"Items: {product_names}")
        if order_data.delivery_method == "pickup":
            notes_parts.append("Delivery: Pickup")
        else:
            notes_parts.append("Delivery: Flat fee delivery")
            if order_data.delivery_address:
                notes_parts.append(f"Address: {order_data.delivery_address}")
            if order_data.delivery_city:
                notes_parts.append(f"City: {order_data.delivery_city}")
        if order_data.billing_address:
            notes_parts.append(f"Billing address: {order_data.billing_address}")
        if order_data.billing_city:
            notes_parts.append(f"Billing city: {order_data.billing_city}")
        if order_data.email:
            notes_parts.append(f"Email: {order_data.email}")
        if order_data.special_request:
            notes_parts.append(f"Special request: {order_data.special_request}")
        if order_data.delivery_fee != delivery_fee:
            notes_parts.append(f"Delivery fee: {delivery_fee}")

        customer = _upsert_storefront_customer(
            db, store.id, order_data.customer_name, order_data.email, order_data.phone, "purchaser"
        )
        db_order = CustomerOrder(
            store_id=order_data.store_id,
            customer_id=customer.id if customer else None,
            order_number=order_number,
            customer_name=order_data.customer_name,
            phone=order_data.phone,
            product_name=product_names[:255],
            product_image=next((product.image_url for product, _ in verified_items if product.image_url), None),
            quantity=sum(quantity for _, quantity in verified_items),
            total_amount=total_amount,
            status="pending",
            payment_status="unpaid",
            delivery_status="pending" if order_data.delivery_method == "delivery" else "pickup",
            customer_profile="\n".join(notes_parts),
        )

        db.add(db_order)
        db.commit()
        db.refresh(db_order)

        # A pending/unpaid checkout is not a purchase. Purchase segments are
        # populated when payment is confirmed by the paid-order flow.

        # Auto-create delivery if delivery method is "delivery" and address provided
        if order_data.delivery_method == "delivery" and order_data.delivery_address:
            _auto_create_delivery(db, db_order, order_data.delivery_address, order_data.delivery_city)
            db.refresh(db_order)

        return db_order

    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creating order: {str(e)}"
        )


def _store_paynow(store: Store, order_number: str, db: Session):
    """Build the Paynow client from this store's saved credentials, never global keys."""
    methods = store.payment_methods if isinstance(store.payment_methods, dict) else {}
    config = methods.get("Paynow") or methods.get("paynow") or {}
    fields = config.get("fields") or {} if isinstance(config, dict) else {}
    selected = [key for key, value in methods.items() if key.lower() != "paynow" and isinstance(value, dict) and value.get("enabled")]
    integration_id = str(fields.get("integration_id") or fields.get("Integration ID") or "").strip()
    integration_key = str(fields.get("integration_key") or fields.get("Integration Key") or "").strip()
    if not integration_id or not integration_key or not selected:
        raise HTTPException(status_code=400, detail="This store has not completed its Paynow setup or enabled a payment method")
    try:
        from paynow import Paynow
        from modules.storefront.router import storefront_slug_for
        store_slug = storefront_slug_for(store, db)
        return Paynow(
            integration_id,
            integration_key,
            f"https://storefront.shopivell.com/store/{store_slug}/checkout?paynow_order={order_number}",
            "https://api.shopivell.com/v1/api/orders/public/paynow/callback",
        ), integration_key
    except ImportError as exc:
        logger.exception("Paynow SDK is missing")
        raise HTTPException(status_code=503, detail="Paynow checkout is temporarily unavailable") from exc


@order_router.post("/public/paynow")
async def create_public_paynow_order(order_data: PublicOrderCreate, db: Session = Depends(get_db)):
    """Create the verified public order, then start a hosted Paynow checkout."""
    order = await create_public_order(order_data, db)
    store = db.query(Store).filter(Store.id == order.store_id).first()
    paynow, _ = _store_paynow(store, order.order_number, db)
    payment = paynow.create_payment(f"Shopivell order {order.order_number}", order_data.email or f"{order_data.phone}@storefront.shopivell.com")
    payment.add(f"Order {order.order_number}", float(order.total_amount))
    try:
        response = paynow.send(payment)
    except Exception as exc:
        logger.exception("Paynow initiation failed for storefront order %s", order.order_number)
        raise HTTPException(status_code=502, detail="Paynow could not start checkout. Please try again or contact the store.") from exc
    if not getattr(response, "success", False) or not getattr(response, "redirect_url", None) or not getattr(response, "poll_url", None):
        logger.warning("Paynow rejected storefront order %s: %s", order.order_number, getattr(response, "error", "unknown error"))
        raise HTTPException(status_code=502, detail="Paynow could not start checkout. Please check the store's Paynow integration settings.")
    import json
    order.payment_method = "paynow"
    order.payment_status = "pending"
    order.transaction_id = str(getattr(response, "payment_reference", "") or "")[:100] or None
    order.tracking_info = json.dumps({"paynow_poll_url": response.poll_url})
    db.commit()
    return {"order_number": order.order_number, "redirect_url": response.redirect_url, "payment_status": "pending"}


@order_router.post("/public/paynow/callback")
async def storefront_paynow_callback(request: Request, db: Session = Depends(get_db)):
    """Verify Paynow's signed result using the integration key for the order's store."""
    import hashlib
    import hmac
    from urllib.parse import parse_qsl
    try:
        fields = parse_qsl((await request.body()).decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid Paynow callback")
    names = [key.lower() for key, _ in fields]
    if names.count("hash") != 1 or len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="Invalid Paynow callback")
    data = {key.lower(): value for key, value in fields}
    reference = data.get("reference", "")
    order_number = reference.removeprefix("Order ").strip()
    order = db.query(CustomerOrder).filter(CustomerOrder.order_number == order_number).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    store = db.query(Store).filter(Store.id == order.store_id).first()
    _, integration_key = _store_paynow(store, order_number, db)
    expected_hash = hashlib.sha512(("".join(value for key, value in fields if key.lower() != "hash") + integration_key).encode()).hexdigest().upper()
    if not hmac.compare_digest(expected_hash, data.get("hash", "").upper()):
        raise HTTPException(status_code=403, detail="Invalid Paynow signature")
    try:
        from decimal import Decimal, InvalidOperation
        received = Decimal(data.get("amount", "")).quantize(Decimal("0.01"))
        expected_amount = Decimal(str(order.total_amount)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=400, detail="Invalid payment amount")
    if received != expected_amount:
        raise HTTPException(status_code=400, detail="Payment amount does not match the order")
    pay_status = data.get("status", "").strip().lower()
    if pay_status in {"paid", "awaiting delivery", "delivered"}:
        order.payment_status = "paid"
        order.status = "confirmed" if order.status == "pending" else order.status
        db.commit()
        try:
            from modules.customers.paid_order import link_paid_order_customer
            link_paid_order_customer(db, order)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Paynow confirmed order %s but customer linking failed", order_number)
    elif pay_status in {"failed", "cancelled", "canceled"} and order.payment_status != "paid":
        order.payment_status = "failed" if pay_status == "failed" else "cancelled"
        db.commit()
    return {"received": True}


@order_router.get("/public/paynow/status/{order_number}")
async def storefront_paynow_status(order_number: str, db: Session = Depends(get_db)):
    """Check an order's server-side Paynow status after the shopper returns."""
    import json
    order = db.query(CustomerOrder).filter(CustomerOrder.order_number == order_number).first()
    if not order or order.payment_method != "paynow":
        raise HTTPException(status_code=404, detail="Paynow order not found")
    if order.payment_status != "paid":
        try:
            tracking = json.loads(order.tracking_info or "{}")
            poll_url = tracking.get("paynow_poll_url")
            if poll_url:
                store = db.query(Store).filter(Store.id == order.store_id).first()
                paynow, _ = _store_paynow(store, order_number, db)
                result = await __import__("asyncio").to_thread(paynow.check_transaction_status, poll_url)
                if getattr(result, "paid", False):
                    order.payment_status = "paid"
                    order.status = "confirmed" if order.status == "pending" else order.status
                    db.commit()
        except HTTPException:
            raise
        except Exception:
            logger.exception("Paynow status check failed for order %s", order_number)
    return {"order_number": order.order_number, "payment_status": order.payment_status or "pending"}


def _contipay_merchant_id(store: Store) -> int:
    from modules.orders.contipay import store_contipay_config

    merchant_id, selected = store_contipay_config(store)
    methods = store.payment_methods if isinstance(store.payment_methods, dict) else {}
    config = methods.get("ContiPay") or methods.get("contipay") or {}
    if not isinstance(config, dict) or not config.get("enabled") or not merchant_id or not selected:
        raise HTTPException(status_code=400, detail="This store's ContiPay sub-merchant setup is incomplete")
    return merchant_id


async def _refresh_contipay_order(order: CustomerOrder, store: Store, db: Session) -> str:
    import json
    from decimal import Decimal, InvalidOperation
    from modules.orders.contipay import contipay_payment_state, contipay_request

    tracking = json.loads(order.tracking_info or "{}")
    merchant_id = int(tracking.get("contipay_merchant_id") or _contipay_merchant_id(store))
    provider_reference = tracking.get("contipay_reference") or order.order_number
    result = await contipay_request(
        "GET",
        "/acquire/payment",
        params={"merchantRef": provider_reference, "merchantId": merchant_id},
    )
    response_message = str(result.get("message") or "").lower()
    if "not found" in response_message or "was not found" in response_message:
        logger.info("ContiPay has not made order %s available to status lookup yet", order.order_number)
        return order.payment_status or "pending"
    transaction = result.get("transaction")
    if not isinstance(transaction, dict):
        raise HTTPException(status_code=502, detail="ContiPay returned no transaction to verify")
    if str(transaction.get("merchantRef") or "") != provider_reference:
        raise HTTPException(status_code=502, detail="ContiPay returned a payment for another order")
    if str(transaction.get("merchantId") or "") != str(merchant_id):
        raise HTTPException(status_code=502, detail="ContiPay returned a payment for another merchant")
    if str(transaction.get("currencyCode") or "").upper() != str(store.currency or "USD").upper():
        raise HTTPException(status_code=502, detail="ContiPay returned a payment in another currency")
    expected_provider = tracking.get("contipay_provider_code")
    if expected_provider and str(transaction.get("providerCode") or "").upper() != str(expected_provider).upper():
        raise HTTPException(status_code=502, detail="ContiPay returned a payment from another provider")
    try:
        if Decimal(str(transaction.get("amount"))).quantize(Decimal("0.01")) != Decimal(str(order.total_amount)).quantize(Decimal("0.01")):
            raise HTTPException(status_code=502, detail="ContiPay returned a payment amount that does not match this order")
    except (InvalidOperation, TypeError) as exc:
        raise HTTPException(status_code=502, detail="ContiPay returned an invalid payment amount") from exc
    payment_state = contipay_payment_state(result)
    if payment_state == "paid" and order.payment_status != "paid":
        order.payment_status = "paid"
        order.status = "confirmed" if order.status == "pending" else order.status
        db.commit()
        try:
            from modules.customers.paid_order import link_paid_order_customer
            link_paid_order_customer(db, order)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("ContiPay confirmed order %s but customer linking failed", order.order_number)
    elif payment_state == "failed" and order.payment_status != "paid":
        order.payment_status = "failed"
        db.commit()
    return order.payment_status or payment_state


@order_router.post("/public/contipay")
async def create_public_contipay_order(order_data: PublicOrderCreate, db: Session = Depends(get_db)):
    """Create an order and initiate ContiPay direct payment without leaving Shopivell."""
    import json
    import re
    from decimal import Decimal
    from modules.orders.contipay import (
        contipay_client_configured,
        contipay_payment_state,
        contipay_provider_code,
        contipay_provider_name,
        contipay_request,
        contipay_response_message,
        store_contipay_config,
    )
    from modules.storefront.router import storefront_slug_for

    store = db.query(Store).filter(Store.id == order_data.store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    merchant_id = _contipay_merchant_id(store)
    if not contipay_client_configured():
        raise HTTPException(status_code=503, detail="ContiPay payments are not configured")
    selected_methods = store_contipay_config(store)[1]
    selected_method = next((method for method in selected_methods if method.lower() == (order_data.payment_provider or "").lower()), None)
    provider_code = contipay_provider_code(selected_method or "")
    provider_name = contipay_provider_name(selected_method or "")
    if not selected_method or not provider_code or not provider_name:
        raise HTTPException(status_code=400, detail="Choose a ContiPay payment method enabled for this store")
    national_id = (order_data.payment_national_id or "").strip()
    if not national_id:
        raise HTTPException(status_code=400, detail="Enter the payer's national ID")
    card_method = selected_method.lower() in {"visa", "mastercard", "zimswitch"}
    account_number = re.sub(r"\s+", "", order_data.payment_account_number or "")
    if selected_method.lower() in {"ecocash", "onemoney", "innbucks", "o'mari"}:
        digits = re.sub(r"\D", "", account_number)
        if digits.startswith("263") and len(digits) == 12:
            digits = "0" + digits[3:]
        elif len(digits) == 9 and digits.startswith("7"):
            digits = "0" + digits
        account_number = digits
    if not account_number:
        raise HTTPException(status_code=400, detail="Enter the phone or card number for the selected payment method")
    if card_method:
        if not order_data.payment_card_expiry or not order_data.payment_card_cvv:
            raise HTTPException(status_code=400, detail="Enter the card expiry and security code")
        if not re.fullmatch(r"[0-9]{12,19}", re.sub(r"\D", "", account_number)):
            raise HTTPException(status_code=400, detail="Enter a valid card number")
        if not re.fullmatch(r"[0-9]{2}/[0-9]{2,4}", order_data.payment_card_expiry.strip()):
            raise HTTPException(status_code=400, detail="Enter the card expiry as MM/YY")
        if not re.fullmatch(r"[0-9]{3,4}", order_data.payment_card_cvv.strip()):
            raise HTTPException(status_code=400, detail="Enter a valid card security code")
    elif not re.fullmatch(r"[0-9+() -]{7,24}", account_number):
        raise HTTPException(status_code=400, detail="Enter a valid phone number for the selected payment method")
    order = await create_public_order(order_data, db)
    name_parts = (order_data.customer_name or "Shopper").strip().split(None, 1)
    customer = {
        "firstName": name_parts[0][:100] if name_parts else "Shopper",
        "surname": (name_parts[1] if len(name_parts) > 1 else "Shopper")[:100],
        "middleName": "",
        "cell": order_data.phone.strip(),
        "nationalId": national_id,
        "countryCode": (store.country_code or "ZW").upper(),
    }
    if order_data.email and order_data.email.strip():
        customer["email"] = order_data.email.strip()
    request_body = {
        "customer": customer,
        "transaction": {
            "providerCode": provider_code,
            "providerName": provider_name,
            "currencyCode": (store.currency or "USD").upper(),
            "merchantId": merchant_id,
            "reference": order.order_number,
            "description": f"Shopivell order {order.order_number}",
            "amount": float(Decimal(str(order.total_amount)).quantize(Decimal("0.01"))),
            "webhookUrl": "https://api.shopivell.com/v1/api/orders/public/contipay/callback",
            "successUrl": f"https://storefront.shopivell.com/store/{storefront_slug_for(store, db)}/checkout",
            "cancelUrl": f"https://storefront.shopivell.com/store/{storefront_slug_for(store, db)}/checkout",
        },
        "accountDetails": {
            "accountNumber": re.sub(r"\D", "", account_number),
            "accountName": (order_data.customer_name or "Shopper")[:100],
        },
    }
    if card_method:
        expiry = order_data.payment_card_expiry.strip()
        month, year = expiry.split("/", 1)
        if len(year) == 2:
            year = f"20{year}"
        request_body["accountDetails"]["accountExtra"] = {
            "expiry": f"{month}/{year}",
            "code": order_data.payment_card_cvv.strip(),
        }
    try:
        result = await contipay_request("POST", "/acquire/payment", payload=request_body)
    except HTTPException:
        order.payment_method = "contipay"
        order.payment_status = "failed"
        db.commit()
        raise
    order.payment_method = "contipay"
    order.payment_status = contipay_payment_state(result)
    if order.payment_status not in {"paid", "failed"}:
        order.payment_status = "pending"
    if order.payment_status == "paid" and order.status == "pending":
        order.status = "confirmed"
    order.tracking_info = json.dumps({
        "contipay_reference": order.order_number,
        "contipay_merchant_id": merchant_id,
        "contipay_provider_code": provider_code,
    })
    db.commit()
    if order.payment_status == "paid":
        try:
            from modules.customers.paid_order import link_paid_order_customer
            link_paid_order_customer(db, order)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("ContiPay confirmed order %s but customer linking failed", order.order_number)
    return {
        "order_number": order.order_number,
        "payment_status": order.payment_status,
        "payment_message": contipay_response_message(result) or "Follow the payment prompt from your selected provider. You can stay on this page while we confirm payment.",
    }


@order_router.get("/public/contipay/status/{order_number}")
async def storefront_contipay_status(order_number: str, db: Session = Depends(get_db)):
    order = db.query(CustomerOrder).filter(CustomerOrder.order_number == order_number).first()
    if not order or order.payment_method != "contipay":
        raise HTTPException(status_code=404, detail="ContiPay order not found")
    if order.payment_status != "paid":
        store = db.query(Store).filter(Store.id == order.store_id).first()
        if not store:
            raise HTTPException(status_code=404, detail="Store not found")
        await _refresh_contipay_order(order, store, db)
    return {"order_number": order.order_number, "payment_status": order.payment_status or "pending"}


async def _reconcile_contipay_callback_order(order_id: uuid.UUID) -> None:
    from database import SessionLocal

    with SessionLocal() as session:
        order = session.query(CustomerOrder).filter(CustomerOrder.id == order_id).first()
        if not order or order.payment_status == "paid":
            return
        store = session.query(Store).filter(Store.id == order.store_id).first()
        if not store:
            return
        try:
            await _refresh_contipay_order(order, store, session)
        except Exception:
            logger.exception("ContiPay callback reconciliation failed for order %s", order.order_number)


@order_router.post("/public/contipay/callback")
async def storefront_contipay_callback(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Treat callbacks only as a signal; confirm state with the authenticated status API."""
    import hmac
    import json
    import os

    expected_token = os.getenv("CONTIPAY_WEBHOOK_TOKEN", "").strip()
    if expected_token:
        authorization = request.headers.get("authorization", "")
        supplied_token = authorization[7:] if authorization.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied_token, expected_token):
            raise HTTPException(status_code=401, detail="Invalid ContiPay webhook token")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid ContiPay callback") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid ContiPay callback")
    reference = str(payload.get("merchantRef") or payload.get("reference") or "").strip()
    if not reference or payload.get("statusCode") is None:
        raise HTTPException(status_code=400, detail="ContiPay callback is missing its reference or status")
    order = db.query(CustomerOrder).filter(CustomerOrder.order_number == reference).first()
    if not order or order.payment_method != "contipay":
        raise HTTPException(status_code=404, detail="ContiPay order not found")
    store = db.query(Store).filter(Store.id == order.store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    tracking = json.loads(order.tracking_info or "{}")
    expected_merchant = tracking.get("contipay_merchant_id") or _contipay_merchant_id(store)
    if payload.get("merchantId") is not None and str(payload["merchantId"]) != str(expected_merchant):
        raise HTTPException(status_code=400, detail="ContiPay callback merchant does not match the order")
    if payload.get("currencyCode") is not None and str(payload["currencyCode"]).upper() != str(store.currency or "USD").upper():
        raise HTTPException(status_code=400, detail="ContiPay callback currency does not match the order")
    if payload.get("providerCode") is not None and tracking.get("contipay_provider_code") and str(payload["providerCode"]).upper() != str(tracking["contipay_provider_code"]).upper():
        raise HTTPException(status_code=400, detail="ContiPay callback provider does not match the order")
    if payload.get("amount") is not None:
        from decimal import Decimal, InvalidOperation
        try:
            if Decimal(str(payload["amount"])).quantize(Decimal("0.01")) != Decimal(str(order.total_amount)).quantize(Decimal("0.01")):
                raise HTTPException(status_code=400, detail="ContiPay callback amount does not match the order")
        except (InvalidOperation, TypeError) as exc:
            raise HTTPException(status_code=400, detail="ContiPay callback amount is invalid") from exc
    # Webhooks are not signed by default. Record only payment metadata and
    # confirm the final state through ContiPay's authenticated status endpoint.
    logger.info("ContiPay callback merchantRef=%s contiPayRef=%s correlator=%s statusCode=%s", reference, payload.get("contiPayRef"), payload.get("correlator"), payload.get("statusCode"))
    receipt = {key: payload.get(key) for key in ("merchantRef", "contiPayRef", "correlator", "statusCode", "status", "merchantId", "amount", "currencyCode", "providerCode") if payload.get(key) is not None}
    receipts = tracking.get("contipay_webhook_receipts") or []
    if receipt not in receipts:
        receipts.append(receipt)
        tracking["contipay_webhook_receipts"] = receipts[-20:]
        order.tracking_info = json.dumps(tracking)
        db.commit()
    background_tasks.add_task(_reconcile_contipay_callback_order, order.id)
    return {"received": True}
