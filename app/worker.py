"""Background worker. Run it as its own process:  python -m app.worker

It does four small jobs:
  1. reads the outbox and creates budget alert notifications
  2. deletes S3 files that the API could not delete
  3. removes expired idempotency keys
  4. marks import jobs that stopped making progress as failed
"""
import asyncio
import logging
import time
from datetime import date

from sqlalchemy import text

from app.config import get_settings
from app.db import SessionLocal, engine
from app import storage
from app.services.reports import monthly_report

log = logging.getLogger("app.worker")

LEVELS = (80, 100)


async def create_alerts(session, user_id: int, category_id: int, month: date) -> None:
    """Looks at the real total of the category in that month and creates the missing alerts.
    Safe to run any number of times: the unique constraint (category, month, level) means a second insert does nothing."""
    row = (await session.execute(
        text("SELECT c.name, c.monthly_budget, u.base_currency FROM categories c JOIN users u ON u.id = c.user_id "
             "WHERE c.id = :category_id AND c.user_id = :user_id"),
        {"category_id": category_id, "user_id": user_id})).first()
    if row is None or row.monthly_budget is None:
        return  # category deleted, or it has no budget
    report = await monthly_report(session, user_id, row.base_currency, month.year, month.month, category_id)
    percent = report[0]["percent_used"] if report else None
    if percent is None:
        return
    for level in LEVELS:
        if percent >= level:
            await session.execute(
                text("INSERT INTO notifications (user_id, category_id, month, level, message) "
                     "VALUES (:user_id, :category_id, :month, :level, :message) "
                     "ON CONFLICT (category_id, month, level) DO NOTHING"),
                {"user_id": user_id, "category_id": category_id, "month": month, "level": level,
                 "message": f"You have used {percent}% of your {row.name} budget for {month:%B %Y}"
                            + (" (over budget)" if level == 100 else "")})


async def process_outbox(limit: int | None = None) -> int:
    """Handles one batch of events. Returns how many events it took."""
    settings = get_settings()
    async with SessionLocal() as session:
        # FOR UPDATE SKIP LOCKED: two workers never take the same rows, and neither waits for the other.
        events = (await session.execute(
            text("SELECT id, payload FROM outbox_events WHERE processed_at IS NULL ORDER BY id "
                 "LIMIT :limit FOR UPDATE SKIP LOCKED"),
            {"limit": limit or settings.worker_batch_size})).all()
        if not events:
            return 0

        # 100 events for the same category and month need only one calculation
        groups: dict[tuple[int, int, str], list[int]] = {}
        for event in events:
            p = event.payload
            groups.setdefault((p["user_id"], p["category_id"], p["month"]), []).append(event.id)

        for (user_id, category_id, month), ids in groups.items():
            try:
                async with session.begin_nested():  # a failing group rolls back alone
                    await create_alerts(session, user_id, category_id, date.fromisoformat(month))
                await session.execute(text("UPDATE outbox_events SET processed_at = now() WHERE id = ANY(:ids)"),
                                      {"ids": ids})
            except Exception as exc:  # noqa: BLE001
                log.exception("outbox events %s failed", ids)
                # after worker_max_attempts the event is parked (processed_at set) and keeps its last_error
                await session.execute(
                    text("UPDATE outbox_events SET attempts = attempts + 1, last_error = :error, "
                         "processed_at = CASE WHEN attempts + 1 >= :max THEN now() END WHERE id = ANY(:ids)"),
                    {"ids": ids, "error": str(exc)[:500], "max": settings.worker_max_attempts})
        await session.commit()
        return len(events)


async def cleanup_storage(limit: int = 50) -> int:
    async with SessionLocal() as session:
        keys = (await session.execute(
            text("SELECT id, key FROM storage_cleanup ORDER BY id LIMIT :limit FOR UPDATE SKIP LOCKED"),
            {"limit": limit})).all()
        for row in keys:
            if await storage.delete_object(row.key):
                await session.execute(text("DELETE FROM storage_cleanup WHERE id = :id"), {"id": row.id})
            else:
                await session.execute(text("UPDATE storage_cleanup SET attempts = attempts + 1 WHERE id = :id"),
                                      {"id": row.id})
        await session.commit()
        return len(keys)


async def purge_idempotency_keys() -> None:
    async with SessionLocal() as session:
        await session.execute(text("DELETE FROM idempotency_keys WHERE expires_at < now()"))
        await session.commit()


async def fail_stale_imports() -> None:
    async with SessionLocal() as session:
        await session.execute(
            text("UPDATE import_jobs SET status = 'failed', finished_at = now(), "
                 "error_message = 'the import stopped making progress; upload the file again to continue' "
                 "WHERE status IN ('queued', 'running') AND updated_at < now() - make_interval(mins => :mins)"),
            {"mins": get_settings().import_stale_minutes})
        await session.commit()


async def run_forever() -> None:
    settings = get_settings()
    last_housekeeping = 0.0
    while True:
        try:
            taken = await process_outbox()
            await cleanup_storage()
            if time.monotonic() - last_housekeeping > 60:
                await purge_idempotency_keys()
                await fail_stale_imports()
                last_housekeeping = time.monotonic()
        except Exception:  # noqa: BLE001 - e.g. the database is restarting: log it and keep going
            log.exception("worker loop failed")
            taken = 0
            await asyncio.sleep(5)
        # a full batch means there is more waiting: continue after a short pause so the database can breathe
        await asyncio.sleep(settings.worker_pause_seconds if taken >= settings.worker_batch_size
                            else settings.worker_poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(run_forever())
    finally:
        asyncio.run(engine.dispose())
