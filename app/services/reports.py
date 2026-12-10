"""Monthly report, done completely in SQL (one query), not in a Python loop.

Converting an expense to the user's base currency:

    amount_in_base = amount * rate_to_usd(expense currency) / rate_to_usd(base currency)

using the rate of the expense's date. If there is no rate for that exact day, the latest rate BEFORE it is used.
That lookup is a LATERAL subquery: "for this expense row, find the newest rate with valid_on <= spent_on".
It is a single index lookup on the (currency, valid_on) primary key, read backwards.
"""
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_REPORT_SQL = text("""
WITH months(m) AS (
    VALUES (CAST(:prev_month AS date)), (CAST(:month AS date))
),
converted AS (                                   -- join + GROUP BY: one row per (category, month)
    SELECT e.category_id,
           CAST(date_trunc('month', e.spent_on) AS date) AS m,
           SUM(e.amount * er.rate_to_usd / br.rate_to_usd) AS total,
           COUNT(*) FILTER (WHERE er.rate_to_usd IS NULL OR br.rate_to_usd IS NULL) AS unconverted
    FROM expenses e
    LEFT JOIN LATERAL (                          -- rate of the expense currency on (or before) the expense date
        SELECT r.rate_to_usd FROM exchange_rates r
        WHERE r.currency = e.currency AND r.valid_on <= e.spent_on
        ORDER BY r.valid_on DESC LIMIT 1
    ) er ON true
    LEFT JOIN LATERAL (                          -- same for the user's base currency
        SELECT r.rate_to_usd FROM exchange_rates r
        WHERE r.currency = :base AND r.valid_on <= e.spent_on
        ORDER BY r.valid_on DESC LIMIT 1
    ) br ON true
    WHERE e.user_id = :user_id AND e.spent_on >= :prev_month AND e.spent_on < :next_month
      AND (CAST(:category_id AS bigint) IS NULL OR e.category_id = :category_id)   -- optional: one category only
    GROUP BY e.category_id, date_trunc('month', e.spent_on)
),
series AS (                                      -- every category x both months, so empty ones show as 0
    SELECT c.id, c.name, c.monthly_budget, mo.m,
           COALESCE(cv.total, 0) AS total,
           COALESCE(cv.unconverted, 0) AS unconverted,
           LAG(COALESCE(cv.total, 0)) OVER (PARTITION BY c.id ORDER BY mo.m) AS prev_total   -- last month's total
    FROM categories c
    CROSS JOIN months mo
    LEFT JOIN converted cv ON cv.category_id = c.id AND cv.m = mo.m
    WHERE c.user_id = :user_id AND (CAST(:category_id AS bigint) IS NULL OR c.id = :category_id)
)
SELECT id AS category_id,
       name AS category,
       monthly_budget AS budget,
       ROUND(total, 2) AS total,
       ROUND(prev_total, 2) AS previous_total,
       ROUND(total - prev_total, 2) AS change,
       CASE WHEN prev_total > 0 THEN ROUND((total - prev_total) * 100 / prev_total, 2) END AS change_percent,
       CASE WHEN monthly_budget > 0 THEN ROUND(total * 100 / monthly_budget, 2) END AS percent_used,
       unconverted AS unconverted_expenses
FROM series
WHERE m = :month
ORDER BY name
""")


def first_of_month(year: int, month: int) -> date:
    return date(year, month, 1)


def add_months(d: date, n: int) -> date:
    index = d.year * 12 + (d.month - 1) + n
    return date(index // 12, index % 12 + 1, 1)


async def monthly_report(
    session: AsyncSession, user_id: int, base_currency: str, year: int, month: int, category_id: int | None = None
) -> list[dict]:
    this_month = first_of_month(year, month)
    result = await session.execute(_REPORT_SQL, {
        "user_id": user_id,
        "base": base_currency,
        "month": this_month,
        "prev_month": add_months(this_month, -1),
        "next_month": add_months(this_month, 1),
        "category_id": category_id,
    })
    return [dict(row) for row in result.mappings()]
