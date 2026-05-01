"""
Queues Google Play nutrition-purchase commands and dispatches to Celery.
"""

from app.celery_app import celery_app
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits._deps.config import (
    HighConcurrencyConfig,
)
from app.fittbot_api.v2.Fymble_Payments.Subscriptions_AiCredits.shared.async_command_store import (
    AsyncCommandStore,
    CommandRecord,
)
from .schemas import NutritionPurchaseRequest, NutritionVerifyRequest


class GooglePlayNutritionDispatcher:
   
    def __init__(self, store: AsyncCommandStore, config: HighConcurrencyConfig):
        self.store = store
        self.config = config

    async def enqueue_purchase(
        self, payload: NutritionPurchaseRequest, *, client_id: str
    ) -> CommandRecord:
        record = await self.store.create(
            command_type="nutrition_purchase",
            payload={
                "client_id": client_id,
                "product_sku": payload.product_sku,
                "schedule_id": payload.schedule_id,
                "booking_date": payload.booking_date,
                "currency": payload.currency,
            },
            idempotency_key=payload.idempotency_key,
            owner_id=client_id,
        )
        self._send_task(self.config.gp_nutrition_purchase_queue_name, record.command_id)
        return record

    async def enqueue_verify(
        self, payload: NutritionVerifyRequest, *, client_id: str
    ) -> CommandRecord:
        record = await self.store.create(
            command_type="nutrition_verify",
            payload={"client_id": client_id, "order_id": payload.order_id},
            idempotency_key=payload.idempotency_key,
            owner_id=client_id,
        )
        self._send_task(self.config.gp_nutrition_verify_queue_name, record.command_id)
        return record

    async def enqueue_webhook(
        self, *, signature: str, raw_body: str
    ) -> CommandRecord:
        record = await self.store.create(
            command_type="nutrition_webhook",
            payload={"signature": signature, "raw_body": raw_body},
        )
        self._send_task(self.config.gp_nutrition_webhook_queue_name, record.command_id)
        return record

    def _send_task(self, task_name: str, command_id: str) -> None:
        celery_app.send_task(task_name, args=[command_id], queue="payments")


