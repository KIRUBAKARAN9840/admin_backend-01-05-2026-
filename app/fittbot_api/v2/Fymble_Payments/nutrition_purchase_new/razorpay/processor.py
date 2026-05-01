"""
Background worker for Razorpay nutrition-package lifecycle.

Mirrors the Google Play processor's table-write logic exactly (Order +
OrderItem + Payment + Entitlement + NutritionEligibility + FittbotPayment +
100 AI credits + 3 reward entries) but adapted for Razorpay (Provider.razorpay_pg,
gateway="razorpay", server-side rzp_create_order on checkout, HMAC signature
verification on the verify call).

Verify uses the dailypass-style pattern (no fallback task, no pending_verify
key, no verify_done flag) — the worker does the work end-to-end with two
fast-path optimisations (capture marker and existing-Payment lookup) and DB
unique constraints as the safety floor.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from redis import Redis
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.config import (
    HighConcurrencyConfig,
    get_payment_settings,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.command_store import (
    CommandStore,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.database import (
    PaymentDatabase,
    run_sync_db_operation,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.models import (
    CreditBalance,
    Entitlement,
    EntType,
    ItemType,
    Order,
    OrderItem,
    Payment,
    Provider,
    StatusEnt,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.sync_service import (
    SubscriptionSyncService,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.event_logger import (
    PaymentEventLogger,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.utils import (
    now_ist,
)
from app.fittbot_api.v1.payments.razorpay_async_gateway import (
    create_order as rzp_create_order,
    get_payment as rzp_get_payment,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits.credits.shared.credit_service import (
    CreditService,
    DuplicateGrantError,
)
from app.fittbot_api.v1.client.client_api.reward_program.reward_service import (
    add_nutrition_purchase_entry_sync,
)
from app.models.nutrition_models import NutritionEligibility
from app.models.fittbot_payments_models import Payment as FittbotPayment

from .schemas import (
    RpNutritionPackageCheckoutCommand,
    RpNutritionPackageCheckoutResult,
    RpNutritionPackageVerifyCommand,
    RpNutritionPackageVerifyResult,
    RpNutritionPackageWebhookCommand,
    RpNutritionPackageWebhookResult,
)

logger = logging.getLogger("payments.nutrition_package.v2.razorpay.processor")
pel = PaymentEventLogger("razorpay", "nutrition_package_purchase")

# ₹1999
NUTRITION_PACKAGE_PRICE_MINOR = 199900
NUTRITION_BONUS_CREDITS = 100
NUTRITION_PACKAGE_FLOW = "nutrition_package_razorpay"

# 4-session schedule (same as GP processor and Fymble module)
SESSION_SCHEDULE = [
    {"seq": 1, "duration_minutes": 60, "unlock_after_days": 0},
    {"seq": 2, "duration_minutes": 30, "unlock_after_days": 7},
    {"seq": 3, "duration_minutes": 30, "unlock_after_days": 7},
    {"seq": 4, "duration_minutes": 60, "unlock_after_days": 7},
]

# Redis key — namespaced under rp_nutrition_pkg to avoid collisions.
_CAPTURE_KEY = "nutrition_pkg:rp:capture:{payment_id}"


def _mask(value: str, left: int = 4, right: int = 4) -> str:
    if not value or len(value) <= left + right:
        return "***"
    return value[:left] + "***" + value[-right:]


def _verify_checkout_signature(
    key_secret: str,
    order_id: str,
    payment_id: str,
    signature: str,
) -> bool:
    """Verify Razorpay checkout signature (HMAC-SHA256 of order_id|payment_id)."""
    try:
        message = f"{order_id}|{payment_id}".encode("utf-8")
        expected = hmac.new(
            key_secret.encode("utf-8"), message, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, signature)
    except Exception:
        return False


def _verify_webhook_signature(
    raw_body: str,
    signature: str,
    webhook_secret: str,
) -> bool:
    """Verify Razorpay webhook signature (HMAC-SHA256 of raw body)."""
    try:
        expected = hmac.new(
            webhook_secret.encode("utf-8"),
            raw_body.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature)
    except Exception:
        return False


class RazorpayNutritionPackageProcessor:
    """Background worker for Razorpay nutrition-package lifecycle."""

    def __init__(
        self,
        config: HighConcurrencyConfig,
        payment_db: PaymentDatabase,
        *,
        redis: Optional[Redis] = None,
    ):
        self.config = config
        self.payment_db = payment_db
        self.settings = get_payment_settings()
        self.redis = redis

    # ================================================================
    # CHECKOUT — pending Order + OrderItem + rzp_create_order
    # ================================================================

    async def process_checkout(self, command_id: str, store: CommandStore) -> None:
        record = await store.mark_processing(command_id)
        payload = RpNutritionPackageCheckoutCommand(**record.payload)
        _start = time.perf_counter()
        pel.checkout_started(
            command_id=command_id,
            client_id=str(payload.client_id),
            plan_sku=payload.product_sku,
        )
        try:
            result = await self._create_order_and_rzp_checkout(payload)
        except Exception as exc:
            pel.checkout_failed(
                command_id=command_id,
                client_id=str(payload.client_id),
                error_code=type(exc).__name__,
                error_detail=str(exc),
                duration_ms=int((time.perf_counter() - _start) * 1000),
            )
            logger.exception("RP nutrition package checkout failed: %s", exc)
            await store.mark_failed(command_id, str(exc))
            return

        pel.checkout_completed(
            command_id=command_id,
            client_id=str(payload.client_id),
            duration_ms=int((time.perf_counter() - _start) * 1000),
            plan_sku=payload.product_sku,
        )
        pel.order_created(
            command_id=command_id,
            client_id=str(payload.client_id),
            plan_sku=payload.product_sku,
        )
        await store.mark_completed(command_id, result)

    async def _create_order_and_rzp_checkout(
        self, payload: RpNutritionPackageCheckoutCommand
    ) -> Dict[str, Any]:
        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                ist_now = now_ist()
                order_id = (
                    f"ord_{ist_now.strftime('%Y%m%d')}"
                    f"_{payload.client_id}"
                    f"_{int(ist_now.timestamp())}"
                )

                order_metadata = {
                    "order_info": {
                        "order_type": "nutrition_package_purchase",
                        "customer_id": payload.client_id,
                        "created_at": ist_now.isoformat(),
                        "currency": payload.currency,
                        "flow": NUTRITION_PACKAGE_FLOW,
                    },
                    "package": {
                        "total_sessions": 4,
                        "session_schedule": SESSION_SCHEDULE,
                    },
                    "payment_summary": {
                        "final_amount_minor": NUTRITION_PACKAGE_PRICE_MINOR,
                        "final_amount_rupees": NUTRITION_PACKAGE_PRICE_MINOR / 100,
                    },
                }

                order = Order(
                    id=order_id,
                    customer_id=payload.client_id,
                    currency=payload.currency,
                    provider=Provider.razorpay_pg.value,
                    gross_amount_minor=NUTRITION_PACKAGE_PRICE_MINOR,
                    status="pending",
                    order_metadata=order_metadata,
                )
                session.add(order)

                sync_service = SubscriptionSyncService(session)
                item_id = sync_service.generate_id("itm")
                item_metadata = {
                    "service_type": "nutrition_package_consultation",
                    "total_sessions": 4,
                    "session_schedule": SESSION_SCHEDULE,
                    "amount": NUTRITION_PACKAGE_PRICE_MINOR / 100,
                }

                order_item = OrderItem(
                    id=item_id,
                    order_id=order_id,
                    item_type=ItemType.fymble_purchase,
                    sku=payload.product_sku,
                    title="Nutrition Package - 4 Sessions",
                    unit_price_minor=NUTRITION_PACKAGE_PRICE_MINOR,
                    qty=1,
                    item_metadata=item_metadata,
                )
                session.add(order_item)
                session.commit()

                # Fetch client phone for Razorpay prefill
                from app.models.fittbot_models.client import Client
                client_contact = (
                    session.query(Client.contact)
                    .filter(Client.client_id == int(payload.client_id))
                    .scalar()
                )

                return {
                    "order_id": order_id,
                    "amount_minor": NUTRITION_PACKAGE_PRICE_MINOR,
                    "currency": payload.currency,
                    "created_at": order.created_at.isoformat(),
                    "prefill": {
                        "email": "support@fymble.app",
                        "contact": client_contact or "",
                    },
                }

            db_result = await run_sync_db_operation(_op)

        # Create Razorpay order outside the DB transaction
        pel.provider_call_started(
            command_id=f"rp_nutr_pkg_checkout_{payload.client_id}",
            provider_endpoint="create_order",
        )
        _prov_start = time.perf_counter()
        try:
            rzp_order = await rzp_create_order(
                amount_minor=db_result["amount_minor"],
                currency=db_result["currency"],
                receipt=db_result["order_id"],
                notes={
                    "flow": NUTRITION_PACKAGE_FLOW,
                    "customer_id": payload.client_id,
                    "product_sku": payload.product_sku,
                    "total_sessions": "4",
                },
            )
            pel.provider_call_completed(
                command_id=f"rp_nutr_pkg_checkout_{payload.client_id}",
                provider_endpoint="create_order",
                duration_ms=int((time.perf_counter() - _prov_start) * 1000),
            )
        except Exception as prov_exc:
            pel.provider_call_failed(
                command_id=f"rp_nutr_pkg_checkout_{payload.client_id}",
                provider_endpoint="create_order",
                error_code=type(prov_exc).__name__,
                duration_ms=int((time.perf_counter() - _prov_start) * 1000),
            )
            raise

        provider_order_id = rzp_order.get("id", "")

        # Update Order with provider_order_id
        with self._session_scope() as session:

            def _update() -> None:
                order = (
                    session.query(Order)
                    .filter(Order.id == db_result["order_id"])
                    .with_for_update()
                    .first()
                )
                if order:
                    order.provider_order_id = provider_order_id
                    session.add(order)
                    session.commit()

            await run_sync_db_operation(_update)

        settings = self.settings
        return RpNutritionPackageCheckoutResult(
            order_id=db_result["order_id"],
            client_id=payload.client_id,
            product_sku=payload.product_sku,
            amount=db_result["amount_minor"],
            currency=db_result["currency"],
            status="pending",
            key_id=settings.razorpay_key_id,
            provider_order_id=provider_order_id,
            prefill=db_result["prefill"],
            expires_at=(now_ist() + timedelta(minutes=15)).isoformat(),
            created_at=db_result["created_at"],
            total_sessions=4,
        ).model_dump()

    # ================================================================
    # VERIFY — signature + capture-marker fast path + DB grant directly
    # (DailyPass-style: the worker does the full work end-to-end. DB
    #  unique constraints + capture marker arbitrate any race with the
    #  webhook.)
    # ================================================================

    async def process_verify(self, command_id: str, store: CommandStore) -> None:
        record = await store.mark_processing(command_id)
        payload = RpNutritionPackageVerifyCommand(**record.payload)
        customer_id = payload.client_id
        razorpay_payment_id = payload.razorpay_payment_id
        order_id = payload.order_id
        _start = time.perf_counter()

        pel.verify_started(command_id=command_id, client_id=str(customer_id))

        # 1. Validate Razorpay checkout signature
        order_row = self._sync_get_order(order_id)
        if not order_row:
            await store.mark_failed(command_id, "order_not_found")
            return

        sig_valid = _verify_checkout_signature(
            self.settings.razorpay_key_secret,
            order_row.get("provider_order_id", ""),
            razorpay_payment_id,
            payload.razorpay_signature,
        )
        if not sig_valid:
            pel.verify_failed(
                command_id=command_id,
                client_id=str(customer_id),
                error_code="invalid_signature",
                duration_ms=int((time.perf_counter() - _start) * 1000),
            )
            await store.mark_failed(command_id, "invalid_razorpay_signature")
            return

        try:
            # 2. Fast path: capture marker (webhook already fulfilled)
            capture_raw = (
                self.redis.get(_CAPTURE_KEY.format(payment_id=razorpay_payment_id))
                if self.redis
                else None
            )
            if capture_raw:
                fast = self._sync_read_fulfillment_state(
                    customer_id, order_id=order_id
                )
                if fast:
                    fast["verify_path"] = "capture_marker_instant"
                    pel.verify_completed(
                        command_id=command_id,
                        client_id=str(customer_id),
                        verify_path="capture_marker_instant",
                        duration_ms=int((time.perf_counter() - _start) * 1000),
                    )
                    await store.mark_completed(command_id, fast)
                    return

            # 3. Fast path: existing Payment in DB (marker may have evicted)
            if self._sync_check_existing_payment(razorpay_payment_id):
                fast = self._sync_read_fulfillment_state(
                    customer_id, order_id=order_id
                )
                if fast:
                    fast["verify_path"] = "existing_payment"
                    pel.verify_completed(
                        command_id=command_id,
                        client_id=str(customer_id),
                        verify_path="existing_payment",
                        duration_ms=int((time.perf_counter() - _start) * 1000),
                    )
                    await store.mark_completed(command_id, fast)
                    return

            # 4. Webhook-preferred wait: poll the capture marker for up to
            #    20s (12 attempts, 600ms → 4s exp backoff). Mirrors the old
            #    DailyPass _await_capture_marker semantics. If the webhook
            #    lands during this window, we read fulfillment from DB and
            #    skip the outbound Razorpay API call.
            awaited = await self._await_capture_marker(razorpay_payment_id)
            if awaited:
                fast = self._sync_read_fulfillment_state(
                    customer_id, order_id=order_id
                )
                if fast:
                    fast["verify_path"] = "capture_marker_awaited"
                    pel.verify_completed(
                        command_id=command_id,
                        client_id=str(customer_id),
                        verify_path="capture_marker_awaited",
                        duration_ms=int((time.perf_counter() - _start) * 1000),
                    )
                    await store.mark_completed(command_id, fast)
                    return

            # 5. Webhook never arrived in time → fall back to Razorpay API.
            #    DB unique constraints arbitrate any race with a late webhook.
            result = await self._verify_via_razorpay(
                customer_id, razorpay_payment_id, order_id
            )
        except Exception as exc:
            pel.verify_failed(
                command_id=command_id,
                client_id=str(customer_id),
                error_code=type(exc).__name__,
                error_detail=str(exc),
                duration_ms=int((time.perf_counter() - _start) * 1000),
            )
            logger.exception("RP nutrition package verify failed: %s", exc)
            await store.mark_failed(command_id, str(exc))
            return

        _dur = int((time.perf_counter() - _start) * 1000)
        if result.get("verified"):
            result["verify_path"] = "razorpay_api_fallback"
            pel.verify_completed(
                command_id=command_id,
                client_id=str(customer_id),
                verify_path="razorpay_api_fallback",
                duration_ms=_dur,
            )
            pel.payment_captured(command_id=command_id, client_id=str(customer_id))
            await store.mark_completed(command_id, result)
        else:
            pel.verify_failed(
                command_id=command_id,
                client_id=str(customer_id),
                error_code="not_verified",
                duration_ms=_dur,
                error_detail=result.get("message"),
            )
            await store.mark_failed(
                command_id, result.get("message", "verify_unsuccessful")
            )

    async def _verify_via_razorpay(
        self,
        customer_id: str,
        razorpay_payment_id: str,
        order_id: Optional[str],
    ) -> Dict[str, Any]:
        """Call Razorpay get_payment, then fulfill in DB."""

        pel.provider_call_started(
            command_id=f"rp_nutr_pkg_verify_{customer_id}",
            provider_endpoint="get_payment",
        )
        _prov_start = time.perf_counter()
        try:
            payment_data = await rzp_get_payment(razorpay_payment_id)
            pel.provider_call_completed(
                command_id=f"rp_nutr_pkg_verify_{customer_id}",
                provider_endpoint="get_payment",
                duration_ms=int((time.perf_counter() - _prov_start) * 1000),
            )
        except Exception as prov_exc:
            pel.provider_call_failed(
                command_id=f"rp_nutr_pkg_verify_{customer_id}",
                provider_endpoint="get_payment",
                error_code=type(prov_exc).__name__,
                duration_ms=int((time.perf_counter() - _prov_start) * 1000),
            )
            raise

        rzp_status = payment_data.get("status", "")
        if rzp_status != "captured":
            return RpNutritionPackageVerifyResult(
                verified=False, captured=False,
                message=f"Payment not captured (status={rzp_status})",
                order_id=order_id,
            ).model_dump()

        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                # Lock the exact order
                the_order = None
                if order_id:
                    the_order = (
                        session.query(Order)
                        .filter(Order.id == order_id)
                        .with_for_update()
                        .first()
                    )
                if not the_order:
                    return RpNutritionPackageVerifyResult(
                        verified=False, captured=False,
                        message="Order not found.",
                        order_id=order_id,
                    ).model_dump()

                # Already fulfilled?
                items = session.query(OrderItem).filter(
                    OrderItem.order_id == the_order.id
                ).all()
                for item in items:
                    existing_ent = session.query(Entitlement).filter(
                        Entitlement.order_item_id == item.id
                    ).first()
                    if existing_ent:
                        return RpNutritionPackageVerifyResult(
                            verified=True, captured=True,
                            message="Already fulfilled",
                            order_id=the_order.id,
                            entitlement_id=existing_ent.id,
                        ).model_dump()

                return self._fulfill_order(
                    session, the_order, items,
                    razorpay_payment_id, payment_data,
                    source="verify",
                )

            return await run_sync_db_operation(_op)

    # ================================================================
    # WEBHOOK — payment.captured -> fulfill, payment.failed -> mark failed
    # ================================================================

    async def process_webhook(self, command_id: str, store: CommandStore) -> None:
        record = await store.mark_processing(command_id)
        payload = RpNutritionPackageWebhookCommand(**record.payload)
        _start = time.perf_counter()
        pel.webhook_received(command_id=command_id)
        try:
            result = await self._handle_webhook(
                payload.raw_body, payload.razorpay_signature
            )
        except Exception as exc:
            pel.webhook_failed(
                command_id=command_id,
                error_code=type(exc).__name__,
                duration_ms=int((time.perf_counter() - _start) * 1000),
                error_detail=str(exc),
            )
            logger.exception("RP nutrition package webhook failed: %s", exc)
            await store.mark_failed(command_id, str(exc))
            return

        pel.webhook_processed(
            command_id=command_id,
            duration_ms=int((time.perf_counter() - _start) * 1000),
            event_type=result.get("event_type"),
            status=result.get("status"),
        )
        await store.mark_completed(command_id, result)

    async def _handle_webhook(
        self, raw_body: str, razorpay_signature: str
    ) -> Dict[str, Any]:
        if not _verify_webhook_signature(
            raw_body, razorpay_signature, self.settings.razorpay_webhook_secret
        ):
            pel.webhook_signature_invalid(command_id="rp_nutrition_pkg_webhook")
            raise ValueError("invalid_webhook_signature")

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid_json: {exc}") from exc

        event_type = payload.get("event", "")
        payment_entity = (
            payload.get("payload", {}).get("payment", {}).get("entity", {})
        )
        razorpay_payment_id = payment_entity.get("id", "")
        razorpay_order_id = payment_entity.get("order_id", "")
        notes = payment_entity.get("notes", {})
        flow = notes.get("flow", "")

        # Only handle the nutrition-package razorpay flow
        if flow != NUTRITION_PACKAGE_FLOW:
            return RpNutritionPackageWebhookResult(
                status="skipped",
                event_type=event_type,
                reason="not_a_nutrition_package_purchase",
            ).model_dump()

        if event_type == "payment.captured":
            return await self._webhook_grant(
                payment_entity, razorpay_payment_id, razorpay_order_id, notes
            )
        elif event_type == "payment.failed":
            return await self._webhook_payment_failed(
                razorpay_order_id, razorpay_payment_id
            )
        else:
            return RpNutritionPackageWebhookResult(
                status="ignored",
                event_type=event_type,
            ).model_dump()

    async def _webhook_grant(
        self,
        payment_entity: dict,
        razorpay_payment_id: str,
        razorpay_order_id: str,
        notes: dict,
    ) -> Dict[str, Any]:
        customer_id = notes.get("customer_id", "")

        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                # Find the order created by checkout
                the_order = (
                    session.query(Order)
                    .filter(Order.provider_order_id == razorpay_order_id)
                    .with_for_update()
                    .first()
                )

                if not the_order:
                    return RpNutritionPackageWebhookResult(
                        status="skipped",
                        event_type="payment.captured",
                        reason="no_order_found_for_razorpay_order_id",
                    ).model_dump()

                # Already fulfilled? Idempotent.
                items = session.query(OrderItem).filter(
                    OrderItem.order_id == the_order.id
                ).all()
                for item in items:
                    existing_ent = session.query(Entitlement).filter(
                        Entitlement.order_item_id == item.id
                    ).first()
                    if existing_ent:
                        return RpNutritionPackageWebhookResult(
                            status="already_processed",
                            event_type="payment.captured",
                            order_id=the_order.id,
                            entitlement_id=existing_ent.id,
                        ).model_dump()

                fulfill_result = self._fulfill_order(
                    session, the_order, items,
                    razorpay_payment_id, payment_entity,
                    source="webhook",
                    event_type="payment.captured",
                )

                return RpNutritionPackageWebhookResult(
                    status="processed",
                    event_type="payment.captured",
                    order_id=fulfill_result.get("order_id"),
                    payment_id=fulfill_result.get("payment_id"),
                    entitlement_id=fulfill_result.get("entitlement_id"),
                    eligibility_id=fulfill_result.get("eligibility_id"),
                    credits_granted=fulfill_result.get("credits_granted"),
                    credits_balance=fulfill_result.get("credits_balance"),
                ).model_dump()

            result = await run_sync_db_operation(_op)

        # Post-DB: set capture marker so any concurrent verify hits the fast path.
        if self.redis and razorpay_payment_id:
            self.redis.set(
                _CAPTURE_KEY.format(payment_id=razorpay_payment_id),
                json.dumps({
                    "event_type": "payment.captured",
                    "granted_at": now_ist().isoformat(),
                }),
                ex=self.config.rp_nutrition_pkg_capture_cache_ttl_seconds,
            )
        return result

    async def _webhook_payment_failed(
        self, razorpay_order_id: str, razorpay_payment_id: str
    ) -> Dict[str, Any]:
        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                order = (
                    session.query(Order)
                    .filter(Order.provider_order_id == razorpay_order_id)
                    .with_for_update()
                    .first()
                )
                if order and order.status == "pending":
                    order.status = "failed"
                    session.add(order)
                session.commit()
                return RpNutritionPackageWebhookResult(
                    status="processed",
                    event_type="payment.failed",
                    order_id=order.id if order else None,
                ).model_dump()

            return await run_sync_db_operation(_op)

    # ================================================================
    # CORE FULFILLMENT — mirrors GP _fulfill_order exactly
    # Payment + Entitlement + NutritionEligibility + FittbotPayment +
    # 100 AI credits + 3 reward entries. NO NutritionBooking.
    # ================================================================

    def _fulfill_order(
        self,
        session: Session,
        order: Order,
        items: list,
        razorpay_payment_id: str,
        payment_data: Dict[str, Any],
        *,
        source: str = "verify",
        event_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        sync_service = SubscriptionSyncService(session)
        customer_id = order.customer_id

        # ── 1. Mark order paid ────────────────────────────────────────
        order.status = "paid"
        session.add(order)

        # ── 2. Create Payment (idempotent on provider_payment_id) ─────
        existing_payment = (
            session.query(Payment)
            .filter(
                Payment.provider == Provider.razorpay_pg.value,
                Payment.provider_payment_id == razorpay_payment_id,
            )
            .first()
        )

        if existing_payment:
            payment_id = existing_payment.id
        else:
            payment_id = sync_service.generate_id("pay")
            payment = Payment(
                id=payment_id,
                order_id=order.id,
                customer_id=customer_id,
                provider=Provider.razorpay_pg.value,
                provider_payment_id=razorpay_payment_id,
                amount_minor=int(
                    payment_data.get("amount", order.gross_amount_minor)
                ),
                currency=payment_data.get("currency", "INR"),
                status="captured",
                captured_at=now_ist(),
                payment_metadata={
                    "source": source,
                    "flow": NUTRITION_PACKAGE_FLOW,
                    "event_type": event_type,
                    "verified_at": now_ist().isoformat(),
                },
            )
            session.add(payment)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                order = (
                    session.query(Order)
                    .filter(Order.id == order.id)
                    .with_for_update()
                    .first()
                )
                if order and order.status != "paid":
                    order.status = "paid"
                    session.add(order)
                existing_pay = (
                    session.query(Payment)
                    .filter(
                        Payment.provider == Provider.razorpay_pg.value,
                        Payment.provider_payment_id == razorpay_payment_id,
                    )
                    .first()
                )
                payment_id = existing_pay.id if existing_pay else "unknown"

        # ── 3. Create Entitlement (180 days) ──────────────────────────
        entitlement_id = sync_service.generate_id("ent")
        item = items[0] if items else None
        entitlement = Entitlement(
            id=entitlement_id,
            order_item_id=item.id if item else None,
            customer_id=customer_id,
            gym_id=None,
            entitlement_type=EntType.nutrition,
            active_from=now_ist(),
            active_until=now_ist() + timedelta(days=180),
            status=StatusEnt.active,
        )
        session.add(entitlement)
        session.flush()

        # ── 4. Create NutritionEligibility (4 sessions) ───────────────
        eligibility = NutritionEligibility(
            client_id=int(customer_id),
            gym_id=None,
            source_type="fymble_purchase",
            source_id=order.id,
            plan_name="Nutrition Package - 4 Sessions",
            plan_duration_months=0,
            total_sessions=4,
            used_sessions=0,
            remaining_sessions=4,
            session_schedule=SESSION_SCHEDULE,
            last_booking_date=None,
            granted_at=datetime.now(),
            expires_at=datetime.now() + timedelta(days=180),
        )
        session.add(eligibility)
        session.flush()

        # ── 5. Create FittbotPayment (gateway="razorpay") ─────────────
        fittbot_payment = FittbotPayment(
            gym_id=0,
            client_id=int(customer_id),
            entitlement_id=order.id,
            source_type="fymble_purchase",
            amount_gross=order.gross_amount_minor / 100,
            amount_net=0,
            currency="INR",
            gateway="razorpay",
            gateway_payment_id=razorpay_payment_id,
            payment_method="razorpay",
            is_no_cost_emi=False,
            status="paid",
            paid_at=now_ist(),
        )
        session.add(fittbot_payment)

        # ── 6. Grant 100 AI credits ──────────────────────────────────
        credit_svc = CreditService(session)
        credits_granted = NUTRITION_BONUS_CREDITS
        try:
            new_balance = credit_svc.grant_credits(
                client_id=int(customer_id),
                credits=credits_granted,
                txn_type="purchase_bonus",
                source_order_id=order.id,
                description=f"Nutrition package bonus ({credits_granted} credits)",
            )
        except DuplicateGrantError:
            bal = credit_svc._lock_or_create_balance(int(customer_id))
            new_balance = bal.balance

        # ── 7. Grant 3 reward program entries ────────────────────────
        try:
            reward_ok, entries_added, reward_msg = add_nutrition_purchase_entry_sync(
                session=session,
                client_id=int(customer_id),
                source_id=order.id,
            )
            if reward_ok:
                logger.info(
                    "NUTRITION_PKG_RP_REWARD_ENTRIES | order=%s client=%s entries=%d msg=%s",
                    order.id, _mask(customer_id), entries_added, reward_msg,
                )
            else:
                logger.warning(
                    "NUTRITION_PKG_RP_REWARD_SKIP | order=%s client=%s msg=%s",
                    order.id, _mask(customer_id), reward_msg,
                )
        except Exception as reward_exc:
            logger.warning(
                "NUTRITION_PKG_RP_REWARD_ERROR | order=%s client=%s error=%s",
                order.id, _mask(customer_id), reward_exc,
            )

        session.commit()

        # ── 8. Invalidate home cache ─────────────────────────────────
        self._invalidate_home_cache(int(customer_id))

        logger.info(
            "NUTRITION_PKG_RP_FULFILLED | order=%s customer=%s ent=%s elig=%s "
            "sessions=4 credits=%d balance=%d source=%s",
            order.id,
            _mask(customer_id),
            entitlement_id,
            eligibility.id,
            credits_granted,
            new_balance,
            source,
        )

        return RpNutritionPackageVerifyResult(
            verified=True,
            captured=True,
            message="Nutrition package purchased successfully — 4 sessions granted",
            order_id=order.id,
            payment_id=payment_id,
            entitlement_id=entitlement_id,
            eligibility_id=eligibility.id,
            total_sessions=4,
            credits_granted=credits_granted,
            credits_balance=new_balance,
        ).model_dump()

    # ── Sync helpers ──────────────────────────────────────────────────

    def _sync_get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Read order from DB (sync). Returns dict with provider_order_id."""
        with self._session_scope() as session:
            order = session.query(Order).filter(Order.id == order_id).first()
            if not order:
                return None
            return {
                "id": order.id,
                "provider_order_id": order.provider_order_id,
                "customer_id": order.customer_id,
                "status": order.status,
                "gross_amount_minor": order.gross_amount_minor,
            }

    def _sync_check_existing_payment(
        self, razorpay_payment_id: str
    ) -> Optional[Dict[str, Any]]:
        with self._session_scope() as session:
            payment = (
                session.query(Payment)
                .filter(Payment.provider_payment_id == razorpay_payment_id)
                .first()
            )
            if not payment:
                return None
            return {"id": payment.id, "order_id": payment.order_id}

    def _sync_read_fulfillment_state(
        self, customer_id: str, *, order_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        with self._session_scope() as session:
            ent = (
                session.query(Entitlement)
                .filter(
                    Entitlement.customer_id == customer_id,
                    Entitlement.entitlement_type == EntType.nutrition,
                )
                .order_by(Entitlement.created_at.desc())
                .first()
            )
            if not ent:
                return None

            eligibility = None
            if order_id:
                eligibility = (
                    session.query(NutritionEligibility)
                    .filter(
                        NutritionEligibility.client_id == int(customer_id),
                        NutritionEligibility.source_id == order_id,
                    )
                    .first()
                )

            bal = (
                session.query(CreditBalance)
                .filter(CreditBalance.client_id == int(customer_id))
                .first()
            )

            return RpNutritionPackageVerifyResult(
                verified=True,
                captured=True,
                message="Nutrition package verified",
                order_id=order_id,
                entitlement_id=ent.id,
                eligibility_id=eligibility.id if eligibility else None,
                total_sessions=4,
                credits_granted=NUTRITION_BONUS_CREDITS,
                credits_balance=bal.balance if bal else None,
            ).model_dump()

    @staticmethod
    def _invalidate_home_cache(client_id: int) -> None:
        try:
            from app.utils.redis_config import get_redis_sync
            r = get_redis_sync()
            keys = r.keys(f"home:data:{client_id}:*")
            ustate_keys = r.keys(f"home:v2:ustate:{client_id}")
            all_keys = (keys or []) + (ustate_keys or [])
            if all_keys:
                r.delete(*all_keys)
        except Exception:
            pass

    # ── Webhook-preferred capture-marker polling ─────────────────────
    # Mirrors v1 DailyPass _await_capture_marker semantics: poll the
    # Razorpay-payment-keyed capture marker with exponential backoff so
    # verify defers to the webhook when it arrives within the window.

    def _capture_marker_snapshot(
        self, razorpay_payment_id: str
    ) -> Optional[Dict[str, Any]]:
        if not self.redis or not razorpay_payment_id:
            return None
        raw = self.redis.get(_CAPTURE_KEY.format(payment_id=razorpay_payment_id))
        if not raw:
            return None
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            return None

    async def _await_capture_marker(
        self, razorpay_payment_id: str,
    ) -> Optional[Dict[str, Any]]:
        if not self.redis or not razorpay_payment_id:
            return None

        # Match v1 dailypass defaults.
        deadline_seconds = max(
            1,
            getattr(
                self.config,
                "rp_nutrition_pkg_verify_total_timeout_seconds",
                20,
            ),
        )
        attempts = 12
        delay = 0.6
        max_delay = 4.0

        deadline = time.monotonic() + deadline_seconds
        for _ in range(attempts):
            marker = await asyncio.to_thread(
                self._capture_marker_snapshot, razorpay_payment_id
            )
            if marker:
                return marker
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(delay)
            delay = min(max_delay, delay * 1.5)
        return None

    @contextmanager
    def _session_scope(self):
        with self.payment_db.get_session() as session:
            yield session
