from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import current_user
from app.models import User
from app.schemas import MonthlyReport, ReportRow
from app.services.reports import monthly_report

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/monthly", response_model=MonthlyReport)
async def get_monthly_report(
    year: int = Query(ge=2000, le=2100),
    month: int = Query(ge=1, le=12),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    rows = await monthly_report(session, user.id, user.base_currency, year, month)
    return MonthlyReport(
        year=year,
        month=month,
        base_currency=user.base_currency,
        total=sum((r["total"] for r in rows), Decimal("0.00")),
        previous_total=sum((r["previous_total"] for r in rows), Decimal("0.00")),
        categories=[ReportRow(**r) for r in rows],
    )
