"""
Background worker for Google Play (RevenueCat) nutrition-purchase lifecycle.

Mirrors credits/googleplay/processor.py flow exactly:
  purchase  → create pending Order (worker freed instantly)
  verify    → Phase 1: Redis capture check → pending_webhook + 20s fallback
  fallback  → Phase 2: RevenueCat API call → grant if webhook hasn't
  webhook   → grant + complete pending verify

On verified payment, grants ALL of:
  1. Payment record (captured)
  2. Entitlement (nutrition)
  3. NutritionEligibility (1 session, source_type=fymble_purchase, 180 days)
  4. NutritionBooking (chosen date/slot)
  5. FittbotPayment ledger
  6. 100 AI credits via CreditService

Race-condition safety:
  - Order locked with SELECT … FOR UPDATE before any mutation
  - Entitlement existence used as idempotency gate (both webhook & verify check)
  - Done-flag + status re-read prevents double-completion
  - CreditService.grant_credits is idempotent (DuplicateGrantError on re-grant)
"""

import json
import logging
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from redis import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.celery_app import celery_app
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
    CatalogProduct,
    Entitlement,
    EntType,
    ItemType,
    Order,
    OrderItem,
    Payment,
    Provider,
    StatusEnt,
    StatusOrder,
    StatusPayment,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.sync_service import (
    SubscriptionSyncService,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.revenuecat import (
    get_subscriber as rc_get_subscriber,
    RevenueCatAPIError,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.event_logger import (
    PaymentEventLogger,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.utils import (
    now_ist,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits.credits.shared.credit_service import (
    CreditService,
    DuplicateGrantError,
)
from app.models.nutrition_models import (
    NutritionBooking,
    NutritionEligibility,
    NutritionSchedule,
    Nutritionist,
)
from app.models.fittbot_payments_models import Payment as FittbotPayment

from .schemas import (
    NutritionPurchaseCommand,
    NutritionPurchaseResult,
    NutritionVerifyCommand,
    NutritionVerifyResult,
    NutritionWebhookCommand,
    NutritionWebhookResult,
)

logger = logging.getLogger("payments.nutrition.v2.googleplay.processor")
pel = PaymentEventLogger("revenuecat", "nutrition_purchase")

# Fixed price ₹999
NUTRITION_PRICE_MINOR = 99900

# Bonus AI credits on nutrition purchase
NUTRITION_BONUS_CREDITS = 100

# Product SKU for routing
NUTRITION_PRODUCT_PREFIX = "nutrition_"

# ── Redis key templates ───────────────────────────────────────────────
_CAPTURE_KEY = "nutrition:gp:capture:{customer_id}:{order_id}"
_VERIFY_DONE_KEY = "nutrition:gp:verify_done:{command_id}"
_PENDING_VERIFY_KEY = "nutrition:gp:pending_verify:{customer_id}"


def _mask(value: str, left: int = 4, right: int = 4) -> str:
    if not value or len(value) <= left + right:
        return "***"
    return value[:left] + "***" + value[-right:]


class GooglePlayNutritionProcessor:
    """Background worker for Google Play nutrition-purchase lifecycle."""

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
    # PURCHASE — validate slot + create pending Order
    # ================================================================

    async def process_purchase(self, command_id: str, store: CommandStore) -> None:
        record = await store.mark_processing(command_id)
        payload = NutritionPurchaseCommand(**record.payload)
        _start = time.perf_counter()
        pel.checkout_started(
            command_id=command_id,
            client_id=str(payload.client_id),
            plan_sku=payload.product_sku,
        )
        try:
            result = await self._create_pending_order(payload)
        except Exception as exc:
            pel.checkout_failed(
                command_id=command_id,
                client_id=str(payload.client_id),
                error_code=type(exc).__name__,
                error_detail=str(exc),
                duration_ms=int((time.perf_counter() - _start) * 1000),
            )
            logger.exception("Nutrition purchase command failed: %s", exc)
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

    async def _create_pending_order(
        self, payload: NutritionPurchaseCommand
    ) -> Dict[str, Any]:
        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                booking_date = date.fromisoformat(payload.booking_date)

                # 1) Validate schedule exists and is active
                schedule = (
                    session.query(NutritionSchedule)
                    .filter(
                        NutritionSchedule.id == payload.schedule_id,
                        NutritionSchedule.is_active.is_(True),
                    )
                    .first()
                )
                if not schedule:
                    raise ValueError("schedule_not_found_or_inactive")

                # 2) Validate weekday matches
                if booking_date.weekday() != schedule.weekday:
                    raise ValueError("booking_date_weekday_mismatch")

                # 3) Validate date bounds
                if schedule.start_date and booking_date < schedule.start_date:
                    raise ValueError("booking_date_before_schedule_start")
                if schedule.end_date and booking_date > schedule.end_date:
                    raise ValueError("booking_date_after_schedule_end")

                # 4) Cannot book today or past
                if booking_date <= date.today():
                    raise ValueError("cannot_book_today_or_past")

                # 5) Check slot not already booked (FOR UPDATE lock)
                existing_booking = (
                    session.query(NutritionBooking)
                    .filter(
                        NutritionBooking.schedule_id == payload.schedule_id,
                        NutritionBooking.booking_date == booking_date,
                        NutritionBooking.status.in_(["booked", "pending", "attended"]),
                    )
                    .with_for_update()
                    .first()
                )
                if existing_booking:
                    raise ValueError("slot_already_booked")

                # 6) Get nutritionist info
                nutritionist = (
                    session.query(Nutritionist)
                    .filter(Nutritionist.id == schedule.nutritionist_id)
                    .first()
                )

                # 7) Create Order
                ist_now = now_ist()
                order_id = (
                    f"ord_{ist_now.strftime('%Y%m%d')}"
                    f"_{payload.client_id}"
                    f"_{int(ist_now.timestamp())}"
                )

                order_metadata = {
                    "order_info": {
                        "order_type": "nutrition_purchase",
                        "customer_id": payload.client_id,
                        "created_at": ist_now.isoformat(),
                        "currency": payload.currency,
                        "flow": "nutrition_purchase_googleplay",
                    },
                    "booking": {
                        "schedule_id": payload.schedule_id,
                        "booking_date": str(booking_date),
                        "nutritionist_id": schedule.nutritionist_id,
                        "start_time": str(schedule.start_time),
                        "end_time": str(schedule.end_time),
                    },
                    "payment_summary": {
                        "final_amount_minor": NUTRITION_PRICE_MINOR,
                        "final_amount_rupees": NUTRITION_PRICE_MINOR / 100,
                    },
                }

                order = Order(
                    id=order_id,
                    customer_id=payload.client_id,
                    currency=payload.currency,
                    provider=Provider.google_play.value,
                    gross_amount_minor=NUTRITION_PRICE_MINOR,
                    status="pending",
                    order_metadata=order_metadata,
                )
                session.add(order)

                # 8) Create OrderItem
                sync_service = SubscriptionSyncService(session)
                item_id = sync_service.generate_id("itm")
                item_metadata = {
                    "service_type": "nutrition_consultation",
                    "booking_date": str(booking_date),
                    "schedule_id": payload.schedule_id,
                    "nutritionist_id": schedule.nutritionist_id,
                    "start_time": str(schedule.start_time),
                    "end_time": str(schedule.end_time),
                    "amount": NUTRITION_PRICE_MINOR / 100,
                }

                order_item = OrderItem(
                    id=item_id,
                    order_id=order_id,
                    item_type=ItemType.fymble_purchase,
                    sku=payload.product_sku,
                    title="Nutrition Consultation",
                    unit_price_minor=NUTRITION_PRICE_MINOR,
                    qty=1,
                    item_metadata=item_metadata,
                )
                session.add(order_item)
                session.commit()

                return NutritionPurchaseResult(
                    order_id=order.id,
                    client_id=payload.client_id,
                    product_sku=payload.product_sku,
                    amount=NUTRITION_PRICE_MINOR,
                    currency=payload.currency,
                    status="pending",
                    api_key=self.settings.revenuecat_api_key,
                    expires_at=(now_ist() + timedelta(minutes=15)).isoformat(),
                    created_at=order.created_at.isoformat(),
                    booking_date=str(booking_date),
                    schedule_id=payload.schedule_id,
                    nutritionist_name=(
                        nutritionist.full_name if nutritionist else "Nutritionist"
                    ),
                    start_time=str(schedule.start_time),
                    end_time=str(schedule.end_time),
                ).model_dump()

            return await run_sync_db_operation(_op)

    # ================================================================
    # VERIFY — Phase 1: instant Redis check → pending_webhook + fallback
    # ================================================================

    async def process_verify(self, command_id: str, store: CommandStore) -> None:
        """
        Phase 1: one quick Redis check, then exit.
        Worker freed in ~100ms. No sleeping.
        """
        record = await store.mark_processing(command_id)
        payload = NutritionVerifyCommand(**record.payload)
        customer_id = payload.client_id
        order_id = payload.order_id

        pel.verify_started(command_id=command_id, client_id=str(customer_id))

        # Quick check: capture marker for THIS specific order in Redis?
        capture_key = _CAPTURE_KEY.format(customer_id=customer_id, order_id=order_id)
        capture_raw = self.redis.get(capture_key) if self.redis else None
        capture_marker = json.loads(capture_raw) if capture_raw else None

        if capture_marker:
            result = self._sync_read_fulfillment_state(customer_id, order_id=order_id)
            if result:
                result["verify_path"] = "capture_marker_instant"
                pel.verify_completed(
                    command_id=command_id,
                    client_id=str(customer_id),
                    verify_path="capture_marker_instant",
                    duration_ms=0,
                )
                await store.mark_completed(command_id, result)
                return

        # No marker yet — mark as pending_webhook
        if self.redis:
            pending_key = _PENDING_VERIFY_KEY.format(customer_id=customer_id)
            self.redis.set(
                pending_key,
                json.dumps({
                    "command_id": command_id,
                    "customer_id": customer_id,
                }),
                ex=30,
            )

        # Write pending_webhook status directly
        record = await store.get(command_id)
        if record and self.redis:
            data = {
                "command_id": record.command_id,
                "command_type": record.command_type,
                "status": "pending_webhook",
                "payload": record.payload,
                "owner_id": record.owner_id,
                "result": None,
                "error": None,
                "created_at": record.created_at,
                "updated_at": int(time.time()),
            }
            redis_key = store._key(command_id)
            self.redis.set(
                redis_key,
                json.dumps(data),
                ex=self.config.command_ttl_seconds,
            )

        # Schedule fallback task with 20s countdown
        celery_app.send_task(
            self.config.gp_nutrition_verify_fallback_queue_name,
            args=[command_id],
            queue="payments",
            countdown=self.config.gp_nutrition_verify_total_timeout_seconds,
        )

        logger.info(
            "NUTRITION_GP_VERIFY_PENDING_WEBHOOK | customer=%s command=%s fallback_in=%ds",
            _mask(customer_id),
            command_id,
            self.config.gp_nutrition_verify_total_timeout_seconds,
        )

    # ================================================================
    # VERIFY FALLBACK — fires after 20s if webhook didn't complete it
    # ================================================================

    async def process_verify_fallback(
        self, command_id: str, store: CommandStore
    ) -> None:
        # Layer 1: done-flag (set by webhook when it completes the command)
        if self.redis:
            done_key = _VERIFY_DONE_KEY.format(command_id=command_id)
            done_flag = self.redis.get(done_key)
            if done_flag:
                logger.info(
                    "NUTRITION_GP_FALLBACK_SKIPPED | command=%s (done flag set)",
                    command_id,
                )
                return

        # Layer 2: re-read current status from Redis
        current_status = self._sync_read_command_status(store, command_id)
        if current_status == "completed":
            logger.info(
                "NUTRITION_GP_FALLBACK_ALREADY_COMPLETED | command=%s",
                command_id,
            )
            return
        if current_status not in ("pending_webhook", "processing", "queued"):
            logger.info(
                "NUTRITION_GP_FALLBACK_UNEXPECTED_STATUS | command=%s status=%s",
                command_id,
                current_status,
            )
            return

        # Read payload
        record = await store.get(command_id)
        if not record:
            logger.warning(
                "NUTRITION_GP_FALLBACK_COMMAND_NOT_FOUND | command=%s", command_id
            )
            return

        customer_id = record.payload.get("client_id")
        if not customer_id:
            self._sync_write_command_status(
                store, command_id, record, "failed", error="missing_client_id"
            )
            return

        _start = time.perf_counter()
        pel.verify_started(command_id=command_id, client_id=str(customer_id))

        order_id = record.payload.get("order_id")

        try:
            result = await self._verify_via_revenuecat(customer_id, order_id)
        except Exception as exc:
            pel.verify_failed(
                command_id=command_id,
                client_id=str(customer_id),
                error_code=type(exc).__name__,
                error_detail=str(exc),
                duration_ms=int((time.perf_counter() - _start) * 1000),
            )
            logger.exception("Nutrition GP verify fallback failed: %s", exc)
            # Re-read status before overwriting — webhook may have completed it
            if self._sync_read_command_status(store, command_id) != "completed":
                self._sync_write_command_status(
                    store, command_id, record, "failed", error=str(exc)
                )
            return

        _dur = int((time.perf_counter() - _start) * 1000)
        if result.get("verified"):
            result["verify_path"] = "revenuecat_api_fallback"
            pel.verify_completed(
                command_id=command_id,
                client_id=str(customer_id),
                verify_path="revenuecat_api_fallback",
                duration_ms=_dur,
            )
            pel.payment_captured(
                command_id=command_id, client_id=str(customer_id)
            )
        else:
            pel.verify_failed(
                command_id=command_id,
                client_id=str(customer_id),
                error_code="not_verified",
                duration_ms=_dur,
                error_detail=result.get("message"),
            )

        # Re-read status before writing — webhook may have won the race
        if self._sync_read_command_status(store, command_id) == "completed":
            logger.info(
                "NUTRITION_GP_FALLBACK_WEBHOOK_WON_RACE | command=%s",
                command_id,
            )
            return

        final_status = "completed" if result.get("verified") else "failed"
        final_error = None if result.get("verified") else result.get("message")
        self._sync_write_command_status(
            store, command_id, record, final_status,
            result=result, error=final_error,
        )

    async def _verify_via_revenuecat(
        self, customer_id: str, order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Lock order by ID → check if already fulfilled → call RevenueCat → grant."""
        with self._session_scope() as session:
            settings = self.settings

            def _op() -> Dict[str, Any]:
                # 1) Find the EXACT order by ID, lock it
                if order_id:
                    the_order = (
                        session.query(Order)
                        .filter(Order.id == order_id)
                        .with_for_update()
                        .first()
                    )
                else:
                    the_order = (
                        session.query(Order)
                        .filter(
                            Order.customer_id == customer_id,
                            Order.status == "pending",
                            Order.provider == Provider.google_play.value,
                        )
                        .order_by(Order.created_at.desc())
                        .with_for_update()
                        .first()
                    )

                if not the_order:
                    return NutritionVerifyResult(
                        verified=False,
                        captured=False,
                        message="Order not found.",
                    ).model_dump()

                # 2) Already paid? Return existing fulfillment
                if the_order.status == "paid":
                    items = (
                        session.query(OrderItem)
                        .filter(OrderItem.order_id == the_order.id)
                        .all()
                    )
                    for item in items:
                        existing_ent = (
                            session.query(Entitlement)
                            .filter(Entitlement.order_item_id == item.id)
                            .first()
                        )
                        if existing_ent:
                            logger.info(
                                "NUTRITION_GP_VERIFY_ALREADY_PAID | order=%s",
                                the_order.id,
                            )
                            return NutritionVerifyResult(
                                verified=True,
                                captured=True,
                                message="Already fulfilled",
                                order_id=the_order.id,
                                entitlement_id=existing_ent.id,
                            ).model_dump()

                # 3) Still pending — check Entitlement idempotency
                existing_items = (
                    session.query(OrderItem)
                    .filter(OrderItem.order_id == the_order.id)
                    .all()
                )
                for item in existing_items:
                    existing_ent = (
                        session.query(Entitlement)
                        .filter(Entitlement.order_item_id == item.id)
                        .first()
                    )
                    if existing_ent:
                        return NutritionVerifyResult(
                            verified=True,
                            captured=True,
                            message="Already fulfilled",
                            order_id=the_order.id,
                            entitlement_id=existing_ent.id,
                        ).model_dump()

                # 4) Call RevenueCat — filter for nutrition products only
                pel.provider_call_started(
                    command_id=f"nutr_verify_{customer_id}",
                    provider_endpoint="get_subscriber",
                )
                _prov_start = time.perf_counter()
                try:
                    subscriber_data = rc_get_subscriber(
                        app_user_id=customer_id,
                        api_key=settings.revenuecat_api_key,
                    )
                    pel.provider_call_completed(
                        command_id=f"nutr_verify_{customer_id}",
                        provider_endpoint="get_subscriber",
                        duration_ms=int(
                            (time.perf_counter() - _prov_start) * 1000
                        ),
                    )
                except Exception as prov_exc:
                    pel.provider_call_failed(
                        command_id=f"nutr_verify_{customer_id}",
                        provider_endpoint="get_subscriber",
                        error_code=type(prov_exc).__name__,
                        duration_ms=int(
                            (time.perf_counter() - _prov_start) * 1000
                        ),
                    )
                    raise

                # Extract ONLY nutrition products from non_subscriptions
                subscriber = subscriber_data.get("subscriber", {})
                non_subs = subscriber.get("non_subscriptions", {})
                purchase_data = None
                for product_id, purchases in non_subs.items():
                    if product_id.startswith(NUTRITION_PRODUCT_PREFIX) and purchases:
                        purchase_data = purchases[-1]
                        purchase_data["product_identifier"] = product_id
                        break

                if not purchase_data:
                    return NutritionVerifyResult(
                        verified=False,
                        captured=False,
                        message="No nutrition purchase found in RevenueCat.",
                        order_id=the_order.id,
                    ).model_dump()

                store_transaction_id = (
                    purchase_data.get("store_transaction_id")
                    or purchase_data.get("transaction_id")
                    or f"rc_{customer_id}_{int(now_ist().timestamp())}"
                )

                # 5) Grant everything atomically
                return self._fulfill_order(
                    session,
                    the_order,
                    existing_items,
                    store_transaction_id,
                    source="verify_fallback",
                )

            return await run_sync_db_operation(_op)

    # ================================================================
    # WEBHOOK — grant + complete any pending verify command
    # ================================================================

    async def process_webhook(self, command_id: str, store: CommandStore) -> None:
        record = await store.mark_processing(command_id)
        payload = NutritionWebhookCommand(**record.payload)
        _start = time.perf_counter()
        pel.webhook_received(command_id=command_id)
        try:
            result = await self._handle_webhook(payload.signature, payload.raw_body)
        except Exception as exc:
            pel.webhook_failed(
                command_id=command_id,
                error_code=type(exc).__name__,
                duration_ms=int((time.perf_counter() - _start) * 1000),
                error_detail=str(exc),
            )
            logger.exception("Nutrition GP webhook command failed: %s", exc)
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
        self, signature: str, raw_body: str
    ) -> Dict[str, Any]:
        if signature != self.settings.revenuecat_webhook_secret:
            pel.webhook_signature_invalid(command_id="nutrition_gp_webhook")
            raise ValueError("invalid_webhook_signature")

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid_json: {exc}") from exc

        event = payload.get("event", {})
        customer_id = event.get("app_user_id")
        event_type = event.get("type", "UNKNOWN")
        product_id = event.get("product_id", "")

        # Only handle nutrition products
        if not product_id.startswith(NUTRITION_PRODUCT_PREFIX):
            return NutritionWebhookResult(
                status="skipped",
                event_type=event_type,
                reason="not_a_nutrition_product",
            ).model_dump()

        if event_type in ("INITIAL_PURCHASE", "NON_RENEWING_PURCHASE"):
            return await self._webhook_grant(event, customer_id)
        else:
            return NutritionWebhookResult(
                status="ignored",
                event_type=event_type,
            ).model_dump()

    async def _webhook_grant(
        self, event: dict, customer_id: str
    ) -> Dict[str, Any]:
        store_transaction_id = (
            event.get("store_transaction_id")
            or event.get("transaction_id")
            or f"rc_{customer_id}_{int(now_ist().timestamp())}"
        )

        with self._session_scope() as session:

            def _op() -> Dict[str, Any]:
                # 1) Find the exact order by provider_order_id (transaction ID)
                #    or fall back to the latest nutrition order for this customer
                the_order = (
                    session.query(Order)
                    .filter(
                        Order.customer_id == customer_id,
                        Order.provider_order_id == store_transaction_id,
                    )
                    .with_for_update()
                    .first()
                )

                if not the_order:
                    # Find by joining OrderItem to ensure it's a nutrition order
                    the_order = (
                        session.query(Order)
                        .join(OrderItem, OrderItem.order_id == Order.id)
                        .filter(
                            Order.customer_id == customer_id,
                            Order.provider == Provider.google_play.value,
                            OrderItem.item_type == ItemType.fymble_purchase,
                        )
                        .order_by(Order.created_at.desc())
                        .with_for_update()
                        .first()
                    )

                if not the_order:
                    return NutritionWebhookResult(
                        status="skipped",
                        event_type=event.get("type", "UNKNOWN"),
                        reason="no_nutrition_order_found",
                    ).model_dump()

                # 2) Already fulfilled? Check Entitlement
                items = (
                    session.query(OrderItem)
                    .filter(OrderItem.order_id == the_order.id)
                    .all()
                )
                for item in items:
                    existing_ent = (
                        session.query(Entitlement)
                        .filter(Entitlement.order_item_id == item.id)
                        .first()
                    )
                    if existing_ent:
                        logger.info(
                            "NUTRITION_GP_WEBHOOK_ALREADY_FULFILLED | order=%s",
                            the_order.id,
                        )
                        return NutritionWebhookResult(
                            status="already_processed",
                            event_type=event.get("type", "UNKNOWN"),
                            order_id=the_order.id,
                            entitlement_id=existing_ent.id,
                        ).model_dump()

                # 3) Fulfill
                result = self._fulfill_order(
                    session,
                    the_order,
                    items,
                    store_transaction_id,
                    source="webhook",
                    event_type=event.get("type"),
                )

                return NutritionWebhookResult(
                    status="processed",
                    event_type=event.get("type", "UNKNOWN"),
                    order_id=result.get("order_id"),
                    payment_id=result.get("payment_id"),
                    entitlement_id=result.get("entitlement_id"),
                    eligibility_id=result.get("eligibility_id"),
                    booking_id=result.get("booking_id"),
                    credits_granted=result.get("credits_granted"),
                    credits_balance=result.get("credits_balance"),
                ).model_dump()

            result = await run_sync_db_operation(_op)

        # ── Post-DB: set markers + complete pending verify ──────────
        if self.redis and customer_id:
            order_id = result.get("order_id") or "unknown"

            # 1. Set capture marker (for any future verify)
            capture_key = _CAPTURE_KEY.format(
                customer_id=customer_id, order_id=order_id
            )
            self.redis.set(
                capture_key,
                json.dumps({
                    "event_type": event.get("type"),
                    "granted_at": now_ist().isoformat(),
                }),
                ex=self.config.gp_nutrition_capture_cache_ttl_seconds,
            )

            # 2. Check for pending verify command and complete it
            pending_key = _PENDING_VERIFY_KEY.format(customer_id=customer_id)
            pending_raw = self.redis.get(pending_key)
            if pending_raw:
                try:
                    pending = json.loads(pending_raw)
                    pending_cmd_id = pending.get("command_id")
                    if pending_cmd_id:
                        self._complete_pending_verify(
                            pending_cmd_id, result, customer_id
                        )
                except (json.JSONDecodeError, Exception) as exc:
                    logger.warning(
                        "NUTRITION_GP_WEBHOOK_COMPLETE_PENDING_FAILED | err=%s",
                        exc,
                    )
        return result

    # ================================================================
    # CORE FULFILLMENT — single atomic transaction for all 6 writes
    # ================================================================

    def _fulfill_order(
        self,
        session: Session,
        order: Order,
        items: list,
        store_transaction_id: str,
        *,
        source: str = "verify",
        event_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Atomic fulfillment under the caller's FOR UPDATE lock on Order.
        Writes: Payment → Entitlement → NutritionEligibility →
                NutritionBooking → FittbotPayment → 100 AI credits.

        Returns a dict with all created IDs.
        """
        sync_service = SubscriptionSyncService(session)
        customer_id = order.customer_id

        # ── 1. Mark order paid ────────────────────────────────────────
        order.status = "paid"
        order.provider_order_id = store_transaction_id
        session.add(order)

        # ── 2. Create Payment (idempotent on provider_payment_id) ─────
        existing_payment = (
            session.query(Payment)
            .filter(
                Payment.provider == Provider.google_play.value,
                Payment.provider_payment_id == store_transaction_id,
            )
            .first()
        )

        if existing_payment:
            payment_id = existing_payment.id
            logger.info(
                "NUTRITION_GP_PAYMENT_EXISTS | txn=%s payment=%s order=%s",
                store_transaction_id[:12],
                payment_id,
                order.id,
            )
        else:
            payment_id = sync_service.generate_id("pay")
            payment = Payment(
                id=payment_id,
                order_id=order.id,
                customer_id=customer_id,
                provider=Provider.google_play.value,
                provider_payment_id=store_transaction_id,
                amount_minor=order.gross_amount_minor,
                currency="INR",
                status="captured",
                payment_metadata={
                    "source": source,
                    "flow": "nutrition_purchase_googleplay",
                    "event_type": event_type,
                    "verified_at": now_ist().isoformat(),
                },
            )
            session.add(payment)
            # Flush Payment early to catch duplicate before other inserts
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                logger.info(
                    "NUTRITION_GP_PAYMENT_RACE | txn=%s order=%s — already inserted",
                    store_transaction_id[:12],
                    order.id,
                )
                # Re-read order under lock (session was rolled back)
                order = (
                    session.query(Order)
                    .filter(Order.id == order.id)
                    .with_for_update()
                    .first()
                )
                if order and order.status != "paid":
                    order.status = "paid"
                    order.provider_order_id = store_transaction_id
                    session.add(order)
                existing_pay = (
                    session.query(Payment)
                    .filter(
                        Payment.provider == Provider.google_play.value,
                        Payment.provider_payment_id == store_transaction_id,
                    )
                    .first()
                )
                payment_id = existing_pay.id if existing_pay else "unknown"

        # ── 3. Create Entitlement ─────────────────────────────────────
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

        # ── 4. Create NutritionEligibility ────────────────────────────
        eligibility = NutritionEligibility(
            client_id=int(customer_id),
            gym_id=None,
            source_type="fymble_purchase",
            source_id=order.id,
            plan_name="Nutrition Consultation Purchase",
            plan_duration_months=0,
            total_sessions=1,
            used_sessions=0,
            remaining_sessions=1,
            granted_at=datetime.now(),
            expires_at=datetime.now() + timedelta(days=180),
        )
        session.add(eligibility)
        session.flush()  # need eligibility.id for booking

        # ── 5. Create NutritionBooking ────────────────────────────────
        meta = item.item_metadata or {} if item else {}
        schedule_id = meta.get("schedule_id")
        booking_date_str = meta.get("booking_date")
        nutritionist_id = meta.get("nutritionist_id")
        start_time_str = meta.get("start_time")
        end_time_str = meta.get("end_time")

        booking_date = (
            date.fromisoformat(booking_date_str) if booking_date_str else date.today()
        )

        # Parse time strings
        start_time_obj = (
            datetime.strptime(start_time_str, "%H:%M:%S").time()
            if isinstance(start_time_str, str)
            else start_time_str
        )
        end_time_obj = (
            datetime.strptime(end_time_str, "%H:%M:%S").time()
            if isinstance(end_time_str, str)
            else end_time_str
        )

        # Lock the slot to prevent double-booking race
        existing_slot = (
            session.query(NutritionBooking)
            .filter(
                NutritionBooking.schedule_id == schedule_id,
                NutritionBooking.booking_date == booking_date,
                NutritionBooking.status.in_(["booked", "pending", "attended"]),
            )
            .with_for_update()
            .first()
        )

        booking_status = "booked"
        if existing_slot:
            if existing_slot.client_id == int(customer_id):
                # Same client — idempotent, already booked
                booking_id = existing_slot.id
                booking_status = existing_slot.status
            else:
                # Slot taken by someone else — mark as pending for reschedule
                booking_status = "pending"
                logger.warning(
                    "NUTRITION_SLOT_TAKEN | schedule=%s date=%s client=%s",
                    schedule_id,
                    booking_date,
                    _mask(customer_id),
                )

        booking_id = None
        if not existing_slot or existing_slot.client_id != int(customer_id):
            booking = NutritionBooking(
                client_id=int(customer_id),
                eligibility_id=eligibility.id,
                nutritionist_id=nutritionist_id,
                schedule_id=schedule_id,
                booking_date=booking_date,
                start_time=start_time_obj,
                end_time=end_time_obj,
                status=booking_status,
            )
            session.add(booking)
            session.flush()
            booking_id = booking.id
        else:
            booking_id = existing_slot.id

        # ── 6. Create FittbotPayment ──────────────────────────────────
        fittbot_payment = FittbotPayment(
            gym_id=0,
            client_id=int(customer_id),
            entitlement_id=order.id,
            source_type="fymble_purchase",
            amount_gross=order.gross_amount_minor / 100,
            amount_net=0,
            currency="INR",
            gateway="google_play",
            gateway_payment_id=store_transaction_id,
            payment_method="google_play",
            is_no_cost_emi=False,
            status="paid",
            paid_at=now_ist(),
        )
        session.add(fittbot_payment)

        # ── 7. Grant 100 AI credits ──────────────────────────────────
        credit_svc = CreditService(session)
        credits_granted = NUTRITION_BONUS_CREDITS
        try:
            new_balance = credit_svc.grant_credits(
                client_id=int(customer_id),
                credits=credits_granted,
                txn_type="purchase_bonus",
                source_order_id=order.id,
                description=f"Nutrition purchase bonus ({credits_granted} credits)",
            )
        except DuplicateGrantError:
            bal = credit_svc._lock_or_create_balance(int(customer_id))
            new_balance = bal.balance

        session.commit()

        # ── 8. Invalidate home cache ─────────────────────────────────
        self._invalidate_home_cache(int(customer_id))

        logger.info(
            "NUTRITION_GP_FULFILLED | order=%s customer=%s ent=%s elig=%s "
            "booking=%s credits=%d balance=%d source=%s",
            order.id,
            _mask(customer_id),
            entitlement_id,
            eligibility.id,
            booking_id,
            credits_granted,
            new_balance,
            source,
        )

        return NutritionVerifyResult(
            verified=True,
            captured=True,
            message="Nutrition consultation purchased successfully",
            order_id=order.id,
            payment_id=payment_id,
            entitlement_id=entitlement_id,
            eligibility_id=eligibility.id,
            booking_id=booking_id,
            booking_status=booking_status,
            credits_granted=credits_granted,
            credits_balance=new_balance,
        ).model_dump()

    # ================================================================
    # PENDING VERIFY COMPLETION (called by webhook)
    # ================================================================

    def _complete_pending_verify(
        self, command_id: str, webhook_result: Dict[str, Any], customer_id: str
    ) -> None:
        """Webhook completes a pending verify command directly in Redis."""
        if not self.redis:
            return

        key = f"{self.config.gp_nutrition_redis_prefix}:cmd:{command_id}"

        raw = self.redis.get(key)
        if not raw:
            return
        data = json.loads(raw)

        # Only complete if still in a pending state
        if data.get("status") not in ("pending_webhook", "processing", "queued"):
            logger.info(
                "NUTRITION_GP_WEBHOOK_SKIP_COMPLETE | command=%s status=%s",
                command_id,
                data.get("status"),
            )
            return

        # 1. Set done flag FIRST (so fallback sees it before we write status)
        self.redis.set(
            _VERIFY_DONE_KEY.format(command_id=command_id),
            "1",
            ex=60,
        )

        # 2. Write completed status
        data["status"] = "completed"
        data["result"] = NutritionVerifyResult(
            verified=True,
            captured=True,
            message="Nutrition verified via webhook",
            order_id=webhook_result.get("order_id"),
            entitlement_id=webhook_result.get("entitlement_id"),
            eligibility_id=webhook_result.get("eligibility_id"),
            booking_id=webhook_result.get("booking_id"),
            credits_granted=webhook_result.get("credits_granted"),
            credits_balance=webhook_result.get("credits_balance"),
            verify_path="completed_by_webhook",
        ).model_dump()
        data["error"] = None
        data["updated_at"] = int(time.time())
        self.redis.set(key, json.dumps(data), ex=self.config.command_ttl_seconds)

        # 3. Clean up pending key
        self.redis.delete(
            _PENDING_VERIFY_KEY.format(customer_id=customer_id)
        )

        logger.info(
            "NUTRITION_GP_WEBHOOK_COMPLETED_PENDING_VERIFY | command=%s customer=%s",
            command_id,
            _mask(customer_id),
        )

    # ── Sync helpers ──────────────────────────────────────────────────

    def _sync_read_fulfillment_state(
        self, customer_id: str, *, order_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Read fulfillment state from DB when capture marker exists."""
        with self._session_scope() as session:
            query = session.query(Entitlement).filter(
                Entitlement.customer_id == customer_id,
                Entitlement.entitlement_type == EntType.nutrition,
            )
            ent = query.order_by(Entitlement.created_at.desc()).first()
            if not ent:
                return None

            # Find eligibility via order
            eligibility = None
            booking = None
            if order_id:
                eligibility = (
                    session.query(NutritionEligibility)
                    .filter(
                        NutritionEligibility.client_id == int(customer_id),
                        NutritionEligibility.source_id == order_id,
                    )
                    .first()
                )
                if eligibility:
                    booking = (
                        session.query(NutritionBooking)
                        .filter(
                            NutritionBooking.eligibility_id == eligibility.id,
                        )
                        .first()
                    )

            # Read credit balance
            from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.models import (
                CreditBalance,
            )

            bal = (
                session.query(CreditBalance)
                .filter(CreditBalance.client_id == int(customer_id))
                .first()
            )

            return NutritionVerifyResult(
                verified=True,
                captured=True,
                message="Nutrition verified via webhook",
                order_id=order_id,
                entitlement_id=ent.id,
                eligibility_id=eligibility.id if eligibility else None,
                booking_id=booking.id if booking else None,
                booking_status=booking.status if booking else None,
                credits_granted=NUTRITION_BONUS_CREDITS,
                credits_balance=bal.balance if bal else None,
            ).model_dump()

    def _sync_read_command_status(
        self, store: CommandStore, command_id: str
    ) -> Optional[str]:
        if not self.redis:
            return None
        raw = self.redis.get(store._key(command_id))
        if not raw:
            return None
        try:
            return json.loads(raw).get("status")
        except (json.JSONDecodeError, TypeError):
            return None

    def _sync_write_command_status(
        self,
        store: CommandStore,
        command_id: str,
        record,
        status: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        if not self.redis:
            return
        key = store._key(command_id)
        raw = self.redis.get(key)
        if raw:
            data = json.loads(raw)
        else:
            data = {
                "command_id": command_id,
                "command_type": "nutrition_verify",
                "payload": record.payload if record else {},
                "owner_id": record.owner_id if record else None,
                "created_at": record.created_at if record else int(time.time()),
            }
        data["status"] = status
        data["result"] = result
        data["error"] = error
        data["updated_at"] = int(time.time())
        self.redis.set(key, json.dumps(data), ex=self.config.command_ttl_seconds)

    @staticmethod
    def _invalidate_home_cache(client_id: int) -> None:
        """Delete all home cache keys for this client (any geohash)."""
        try:
            from app.utils.redis_config import get_redis_sync
            r = get_redis_sync()
            keys = r.keys(f"home:data:{client_id}:*")
            if keys:
                r.delete(*keys)
        except Exception:
            pass  # non-critical

    @contextmanager
    def _session_scope(self):
        with self.payment_db.get_session() as session:
            yield session
