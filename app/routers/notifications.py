from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import current_user
from app.errors import AppError
from app.models import Notification, User
from app.schemas import NotificationPage

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("", response_model=NotificationPage)
async def list_notifications(
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    stmt = select(Notification).where(Notification.user_id == user.id)
    if cursor is not None:
        try:
            stmt = stmt.where(Notification.id < int(cursor))
        except ValueError:
            raise AppError(400, "invalid_cursor", "The cursor is not valid")
    rows = list((await session.execute(stmt.order_by(Notification.id.desc()).limit(limit + 1))).scalars())
    items = rows[:limit]
    return NotificationPage(items=items, next_cursor=str(items[-1].id) if len(rows) > limit else None)
