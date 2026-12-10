from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import current_user
from app.errors import AppError
from app.models import Category, User
from app.schemas import CategoryIn, CategoryOut, CategorySpendOut
from app.services.reports import first_of_month, monthly_report

router = APIRouter(prefix="/categories", tags=["categories"])


@router.post("", status_code=201, response_model=CategoryOut)
async def create_category(
    body: CategoryIn, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
):
    category = Category(user_id=user.id, name=body.name, monthly_budget=body.monthly_budget)
    session.add(category)
    try:
        await session.commit()
    except IntegrityError:
        raise AppError(409, "category_exists", "You already have a category with this name")
    return category


@router.get("", response_model=list[CategorySpendOut])
async def list_categories(user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """My categories with this month's spend (in my base currency) against the budget."""
    today = datetime.now(timezone.utc).date()
    rows = await monthly_report(session, user.id, user.base_currency, today.year, today.month)
    month = first_of_month(today.year, today.month)
    return [
        CategorySpendOut(
            id=r["category_id"], name=r["category"], monthly_budget=r["budget"],
            month=month, spent_this_month=r["total"], percent_used=r["percent_used"],
        )
        for r in rows
    ]
