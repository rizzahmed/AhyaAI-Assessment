from datetime import date

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OutboxEvent

EXPENSE_CHANGED = "expense.changed"


async def emit_expense_changed(session: AsyncSession, user_id: int, pairs: set[tuple[int, date]]) -> None:
    """Transactional outbox: the event row is written in the SAME transaction as the expense change.
    Either both are saved or neither is. The request never sends the alert itself; the worker does that later.

    The event only says "the total of this category in this month may have changed". It has no amounts. The worker
    recomputes the total from the expenses table, so duplicates and different order cannot make it wrong.
    """
    events = {(category_id, spent_on.replace(day=1).isoformat()) for category_id, spent_on in pairs}
    if events:
        await session.execute(insert(OutboxEvent), [
            {"type": EXPENSE_CHANGED, "payload": {"user_id": user_id, "category_id": category_id, "month": month}}
            for category_id, month in sorted(events)
        ])
