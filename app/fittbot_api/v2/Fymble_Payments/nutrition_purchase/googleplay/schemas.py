"""
Google Play / RevenueCat schemas for nutrition consultation purchases.
"""

from typing import Optional

from pydantic import BaseModel, Field


# ── HTTP request models ─────────────────────────────────────────────

class NutritionPurchaseRequest(BaseModel):
    """Client initiates a nutrition consultation purchase via Google Play."""
    product_sku: str = Field(
        default="nutrition_consultation",
        description="Catalog SKU for nutrition consultation",
    )
    schedule_id: int = Field(..., description="NutritionSchedule ID for the chosen slot")
    booking_date: str = Field(..., description="ISO date string YYYY-MM-DD")
    currency: str = "INR"
    client_id: Optional[str] = None
    idempotency_key: Optional[str] = None


class NutritionVerifyRequest(BaseModel):
    """Client asks us to verify that RevenueCat purchase landed."""
    order_id: str = Field(..., description="Order ID from the purchase step")
    client_id: Optional[str] = None
    idempotency_key: Optional[str] = None


# ── Processor result models ─────────────────────────────────────────

class NutritionPurchaseResult(BaseModel):
    """Returned by process_purchase worker — stored in command.data."""
    order_id: str
    client_id: str
    product_sku: str
    amount: int
    currency: str
    status: str
    api_key: str
    expires_at: str
    created_at: str
    booking_date: str
    schedule_id: int
    nutritionist_name: str
    start_time: str
    end_time: str


class NutritionVerifyResult(BaseModel):
    """Returned by verify/webhook workers — stored in command.data."""
    verified: bool
    captured: bool
    message: str
    order_id: Optional[str] = None
    payment_id: Optional[str] = None
    entitlement_id: Optional[str] = None
    eligibility_id: Optional[int] = None
    booking_id: Optional[int] = None
    booking_status: Optional[str] = None
    credits_granted: Optional[int] = None
    credits_balance: Optional[int] = None
    verify_path: Optional[str] = None


class NutritionWebhookResult(BaseModel):
    """Returned by webhook worker — stored in command.data."""
    status: str
    event_type: str
    order_id: Optional[str] = None
    payment_id: Optional[str] = None
    entitlement_id: Optional[str] = None
    eligibility_id: Optional[int] = None
    booking_id: Optional[int] = None
    credits_granted: Optional[int] = None
    credits_balance: Optional[int] = None
    reason: Optional[str] = None


# ── Internal command payloads (Celery workers) ──────────────────────

class NutritionPurchaseCommand(BaseModel):
    """Payload persisted in Redis, consumed by process_purchase worker."""
    client_id: str
    product_sku: str
    schedule_id: int
    booking_date: str
    currency: str = "INR"


class NutritionVerifyCommand(BaseModel):
    """Payload persisted in Redis, consumed by process_verify worker."""
    client_id: str
    order_id: str


class NutritionWebhookCommand(BaseModel):
    """Payload persisted in Redis, consumed by process_webhook worker."""
    signature: str
    raw_body: str
