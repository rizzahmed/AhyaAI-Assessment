"""exchange rates

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10 18:59:03

"""
import math
from datetime import date, timedelta
from decimal import Decimal
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The primary key (currency, valid_on) is also the index the report uses to find "the latest rate on or
    # before a date" for each expense.
    op.create_table(
        "exchange_rates",
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("valid_on", sa.Date(), nullable=False),
        sa.Column("rate_to_usd", sa.Numeric(precision=18, scale=8), nullable=False),
        sa.PrimaryKeyConstraint("currency", "valid_on"),
    )

    # Seed: one rate per currency per day for the last 90 days. These are made-up demo numbers, not market data.
    # rate_to_usd = how many USD one unit of the currency is worth. They move a little every day.
    base_rates = {"USD": Decimal("1"), "EUR": Decimal("1.08"), "AED": Decimal("0.272294"), "PKR": Decimal("0.00357")}
    today = date.today()
    rows = []
    for days_ago in range(89, -1, -1):
        for currency, base in base_rates.items():
            if currency == "USD":
                rate = base
            else:
                wiggle = Decimal(str(round(1 + 0.004 * math.sin(days_ago * 0.7), 6)))
                rate = (base * wiggle).quantize(Decimal("0.00000001"))
            rows.append({"currency": currency, "valid_on": today - timedelta(days=days_ago), "rate_to_usd": rate})

    rates = sa.table("exchange_rates", sa.column("currency"), sa.column("valid_on"), sa.column("rate_to_usd"))
    op.bulk_insert(rates, rows)


def downgrade() -> None:
    op.drop_table("exchange_rates")
