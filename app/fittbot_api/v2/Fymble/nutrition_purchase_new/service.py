"""
Business logic for the new nutrition purchase flow (4-session package).

Key changes from the original nutrition_purchase:
  - Pay first, book later (no slot selection at purchase time)
  - 4 sessions with staggered unlock (1hr → 30min → 30min → 1hr)
  - User-aware slot display: 60min users see raw slots, 30min users see split slots
  - Time-range overlap conflict detection (partial bookings block full slots)
"""

from datetime import date, datetime, timedelta, time
from typing import Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from redis import asyncio as aioredis

from app.models.nutrition_models import (
    NutritionBooking,
    NutritionEligibility,
    NutritionSchedule,
)
from app.fittbot_api.v1.payments.models.credits import CreditBalance

from .schemas import SESSION_SCHEDULE, NUTRITION_PRICE, NUTRITION_PRICE_MINOR

NUTRITIONIST_ID = 1
SCHEDULE_WINDOW_DAYS = 30


def _time_to_12h(t: time) -> str:
    return datetime.combine(date.min, t).strftime("%I:%M %p")


def _parse_time(s: str) -> time:
    """Parse HH:MM or HH:MM:SS string to time object."""
    parts = s.split(":")
    return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)


def _add_minutes(t: time, minutes: int) -> time:
    """Add minutes to a time object."""
    dt = datetime.combine(date.min, t) + timedelta(minutes=minutes)
    return dt.time()


def _times_overlap(s1: time, e1: time, s2: time, e2: time) -> bool:
    """Check if two time ranges overlap."""
    return s1 < e2 and s2 < e1


class NutritionPurchaseNewService:
    def __init__(self, db: AsyncSession, redis: aioredis.Redis):
        self.db = db
        self.redis = redis

    # ── GET /data — package preview ──────────────────────────────────

    async def get_preview(self) -> dict:
        return {
            "status": 200,
            "price": NUTRITION_PRICE,
            "price_minor": NUTRITION_PRICE_MINOR,
            "total_sessions": 4,
            "session_schedule": SESSION_SCHEDULE,
        }

    # ── GET /status — package status for this client ─────────────────

    async def get_package_status(self, client_id: int) -> dict:
        # Credit balance
        bal_result = await self.db.execute(
            select(CreditBalance.balance).where(CreditBalance.client_id == client_id)
        )
        credits = bal_result.scalar() or 0

        # Find active eligibility with remaining sessions
        eligibility = await self._get_active_eligibility(client_id)

        if not eligibility:
            return {
                "status": 200,
                "has_active_package": False,
                "credits": credits,
                "total_sessions": 0,
                "sessions_used": 0,
                "sessions_remaining": 0,
            }

        next_seq = eligibility.used_sessions + 1
        schedule = eligibility.session_schedule or SESSION_SCHEDULE

        # Find the next session config
        next_session = None
        for s in schedule:
            if s["seq"] == next_seq:
                next_session = s
                break

        if not next_session:
            return {
                "status": 200,
                "has_active_package": True,
                "credits": credits,
                "total_sessions": eligibility.total_sessions,
                "sessions_used": eligibility.used_sessions,
                "sessions_remaining": eligibility.remaining_sessions,
                "eligibility_id": eligibility.id,
            }

        # Calculate unlock date
        unlocked = True
        unlock_date = None
        if next_session["unlock_after_days"] > 0 and eligibility.last_booking_date:
            unlock_date_val = eligibility.last_booking_date + timedelta(
                days=next_session["unlock_after_days"]
            )
            unlocked = date.today() >= unlock_date_val
            if not unlocked:
                unlock_date = unlock_date_val.isoformat()

        return {
            "status": 200,
            "has_active_package": True,
            "credits": credits,
            "total_sessions": eligibility.total_sessions,
            "sessions_used": eligibility.used_sessions,
            "sessions_remaining": eligibility.remaining_sessions,
            "next_session_number": next_seq,
            "next_session_duration": next_session["duration_minutes"],
            "next_session_unlocked": unlocked,
            "next_unlock_date": unlock_date,
            "eligibility_id": eligibility.id,
        }

    # ── GET /dates — available booking dates ─────────────────────────

    async def get_available_dates(self) -> dict:
        today = date.today()
        end_range = today + timedelta(days=SCHEDULE_WINDOW_DAYS)
        schedules = await self._get_active_schedules()

        weekday_map: Dict[int, List[NutritionSchedule]] = {}
        for sch in schedules:
            weekday_map.setdefault(sch.weekday, []).append(sch)

        available_dates: List[date] = []
        for weekday, scheds in weekday_map.items():
            days_ahead = (weekday - today.weekday()) % 7
            first = today + timedelta(days=days_ahead)

            d = first
            while d <= end_range:
                for sch in scheds:
                    start_bound = sch.start_date or today
                    end_bound = sch.end_date or end_range
                    if max(today, start_bound) <= d <= min(end_range, end_bound):
                        available_dates.append(d)
                        break
                d += timedelta(days=7)

        available_dates.sort()
        return {"status": 200, "data": [d.isoformat() for d in available_dates]}

    # ── GET /slots — user-aware slot generation ──────────────────────

    async def get_slots_for_date(
        self, client_id: int, selected_date: date
    ) -> dict:
        today = date.today()
        if selected_date <= today:
            return {"status": 200, "data": []}

        # 1. Determine user's next session duration
        eligibility = await self._get_active_eligibility(client_id)
        if not eligibility:
            # No package — show 1-hour slots (preview mode, all marked unavailable)
            next_duration = 60
        else:
            next_seq = eligibility.used_sessions + 1
            schedule = eligibility.session_schedule or SESSION_SCHEDULE
            next_session = next((s for s in schedule if s["seq"] == next_seq), None)
            next_duration = next_session["duration_minutes"] if next_session else 60

        # 2. Get raw 1-hour schedule slots for this date
        schedules = await self._get_active_schedules()
        day_schedules = [
            sch for sch in schedules
            if sch.weekday == selected_date.weekday()
            and (not sch.start_date or selected_date >= sch.start_date)
            and (not sch.end_date or selected_date <= sch.end_date)
        ]

        if not day_schedules:
            return {"status": 200, "data": []}

        # 3. Get ALL bookings for this date (any user)
        booking_rows = (
            await self.db.execute(
                select(NutritionBooking).where(
                    NutritionBooking.nutritionist_id == NUTRITIONIST_ID,
                    NutritionBooking.booking_date == selected_date,
                    NutritionBooking.status.in_(["booked", "pending", "attended"]),
                )
            )
        ).scalars().all()

        # 4. Generate virtual slots based on duration
        slots = []
        if next_duration == 60:
            # Show 1-hour slots, exclude any with partial/full overlap
            for sch in day_schedules:
                has_overlap = any(
                    _times_overlap(sch.start_time, sch.end_time, b.start_time, b.end_time)
                    for b in booking_rows
                )
                slots.append({
                    "schedule_id": sch.id,
                    "start_time": _time_to_12h(sch.start_time),
                    "end_time": _time_to_12h(sch.end_time),
                    "is_booked": has_overlap,
                    "duration_minutes": 60,
                })
        else:
            # 30-min user: split each 1-hour slot into two halves
            for sch in day_schedules:
                mid_time = _add_minutes(sch.start_time, 30)

                # First half: start → mid
                first_overlap = any(
                    _times_overlap(sch.start_time, mid_time, b.start_time, b.end_time)
                    for b in booking_rows
                )
                slots.append({
                    "schedule_id": sch.id,
                    "start_time": _time_to_12h(sch.start_time),
                    "end_time": _time_to_12h(mid_time),
                    "is_booked": first_overlap,
                    "duration_minutes": 30,
                })

                # Second half: mid → end
                second_overlap = any(
                    _times_overlap(mid_time, sch.end_time, b.start_time, b.end_time)
                    for b in booking_rows
                )
                slots.append({
                    "schedule_id": sch.id,
                    "start_time": _time_to_12h(mid_time),
                    "end_time": _time_to_12h(sch.end_time),
                    "is_booked": second_overlap,
                    "duration_minutes": 30,
                })

        # Sort by start_time
        slots.sort(key=lambda x: datetime.strptime(x["start_time"], "%I:%M %p"))
        return {"status": 200, "data": slots}

    # ── POST /book_slot — book a session post-purchase ───────────────

    async def book_slot(self, client_id: int, payload: dict) -> dict:
        from datetime import date as date_type

        booking_date = date_type.fromisoformat(payload["booking_date"])
        req_start = _parse_time(payload["start_time"])
        req_end = _parse_time(payload["end_time"])

        # 1. Validate eligibility
        eligibility = await self._get_active_eligibility(client_id)
        if not eligibility:
            raise ValueError("no_active_package")

        if eligibility.remaining_sessions <= 0:
            raise ValueError("no_sessions_remaining")

        next_seq = eligibility.used_sessions + 1
        schedule = eligibility.session_schedule or SESSION_SCHEDULE
        next_session = next((s for s in schedule if s["seq"] == next_seq), None)
        if not next_session:
            raise ValueError("no_more_sessions_in_schedule")

        # 2. Validate unlock
        if next_session["unlock_after_days"] > 0 and eligibility.last_booking_date:
            unlock_date = eligibility.last_booking_date + timedelta(
                days=next_session["unlock_after_days"]
            )
            if date.today() < unlock_date:
                raise ValueError(f"session_locked_until_{unlock_date.isoformat()}")

        expected_duration = next_session["duration_minutes"]

        # 3. Validate schedule exists
        sch_result = await self.db.execute(
            select(NutritionSchedule).where(
                NutritionSchedule.id == payload["schedule_id"],
                NutritionSchedule.is_active.is_(True),
            )
        )
        schedule_row = sch_result.scalar_one_or_none()
        if not schedule_row:
            raise ValueError("schedule_not_found_or_inactive")

        # 4. Validate date/weekday
        if booking_date <= date.today():
            raise ValueError("cannot_book_today_or_past")
        if booking_date.weekday() != schedule_row.weekday:
            raise ValueError("booking_date_weekday_mismatch")
        if schedule_row.start_date and booking_date < schedule_row.start_date:
            raise ValueError("booking_date_before_schedule_start")
        if schedule_row.end_date and booking_date > schedule_row.end_date:
            raise ValueError("booking_date_after_schedule_end")

        # 5. Validate time range fits within schedule
        if req_start < schedule_row.start_time or req_end > schedule_row.end_time:
            raise ValueError("time_range_outside_schedule")

        # 6. Check for overlapping bookings (time-range conflict)
        existing_bookings = (
            await self.db.execute(
                select(NutritionBooking).where(
                    NutritionBooking.nutritionist_id == NUTRITIONIST_ID,
                    NutritionBooking.booking_date == booking_date,
                    NutritionBooking.status.in_(["booked", "pending", "attended"]),
                )
            )
        ).scalars().all()

        for b in existing_bookings:
            if _times_overlap(req_start, req_end, b.start_time, b.end_time):
                raise ValueError("slot_time_conflict")

        # 7. Create booking
        booking = NutritionBooking(
            client_id=client_id,
            eligibility_id=eligibility.id,
            nutritionist_id=schedule_row.nutritionist_id,
            schedule_id=schedule_row.id,
            booking_date=booking_date,
            start_time=req_start,
            end_time=req_end,
            status="booked",
            session_number=next_seq,
            duration_minutes=expected_duration,
        )
        self.db.add(booking)

        # 8. Update eligibility
        eligibility.used_sessions += 1
        eligibility.remaining_sessions -= 1
        eligibility.last_booking_date = booking_date
        self.db.add(eligibility)

        await self.db.commit()
        await self.db.refresh(booking)

        # 9. Invalidate home cache
        self._invalidate_home_cache(client_id)

        return {
            "status": 200,
            "message": "Slot booked successfully",
            "booking_id": booking.id,
            "session_number": next_seq,
            "duration_minutes": expected_duration,
            "sessions_remaining": eligibility.remaining_sessions,
        }

    # ── Helpers ───────────────────────────────────────────────────────

    async def _get_active_eligibility(
        self, client_id: int
    ) -> Optional[NutritionEligibility]:
        """Find the most recent active eligibility with remaining sessions."""
        result = await self.db.execute(
            select(NutritionEligibility)
            .where(
                NutritionEligibility.client_id == client_id,
                NutritionEligibility.remaining_sessions > 0,
                NutritionEligibility.source_type == "fymble_purchase",
                or_(
                    NutritionEligibility.expires_at.is_(None),
                    NutritionEligibility.expires_at >= datetime.now(),
                ),
            )
            .order_by(NutritionEligibility.granted_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _get_active_schedules(self) -> List[NutritionSchedule]:
        return (
            await self.db.execute(
                select(NutritionSchedule).where(
                    NutritionSchedule.nutritionist_id == NUTRITIONIST_ID,
                    NutritionSchedule.is_active.is_(True),
                )
            )
        ).scalars().all()

    @staticmethod
    def _invalidate_home_cache(client_id: int) -> None:
        try:
            from app.utils.redis_config import get_redis_sync
            r = get_redis_sync()
            # Invalidate both v1 and v2 home cache
            keys = r.keys(f"home:data:{client_id}:*")
            ustate_keys = r.keys(f"home:v2:ustate:{client_id}")
            all_keys = (keys or []) + (ustate_keys or [])
            if all_keys:
                r.delete(*all_keys)
        except Exception:
            pass
