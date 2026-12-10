import asyncio
from datetime import datetime, timedelta, timezone

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.db import engine
from tests.conftest import auth_headers, make_category, make_expense, set_rates

# Rates used in the report tests (rate_to_usd = USD value of one unit). Base currency of the user: PKR.
#   Sep 1:  USD 1, PKR 0.01 (1 USD = 100 PKR), AED 0.25, EUR 1.2
#   Oct 1:  PKR 0.005 (1 USD = 200 PKR)         <- AED and EUR have NO rate in October: Sep 1 must be used
RATES = [
    ("USD", "2026-09-01", "1"), ("PKR", "2026-09-01", "0.01"), ("AED", "2026-09-01", "0.25"),
    ("EUR", "2026-09-01", "1.2"), ("PKR", "2026-10-01", "0.005"),
]


async def test_monthly_report_with_mixed_currencies_and_a_missing_rate_day(client, auth):
    await set_rates(RATES)
    food = await make_category(client, auth, "Food", "10000.00")
    travel = await make_category(client, auth, "Travel")
    await make_category(client, auth, "Empty")

    # October
    await make_expense(client, auth, food["id"], "1000.00", "PKR", "2026-10-05")  # 1000
    await make_expense(client, auth, food["id"], "100.00", "AED", "2026-10-07")  # no AED rate on Oct 7: uses Sep 1
    #                                                              = 100 * 0.25 = 25 USD / 0.005 = 5000 PKR
    await make_expense(client, auth, food["id"], "10.00", "USD", "2026-10-20")  # 10 / 0.005 = 2000
    # September (last month)
    await make_expense(client, auth, food["id"], "500.00", "PKR", "2026-09-15")  # 500
    await make_expense(client, auth, food["id"], "10.00", "EUR", "2026-09-20")  # 10 * 1.2 = 12 USD / 0.01 = 1200
    await make_expense(client, auth, travel["id"], "100.00", "PKR", "2026-09-10")  # 100
    # other months must not leak in
    await make_expense(client, auth, food["id"], "999.00", "PKR", "2026-08-31")
    await make_expense(client, auth, food["id"], "999.00", "PKR", "2026-11-01")

    r = await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 10}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    rows = {row["category"]: row for row in body["categories"]}

    assert body["base_currency"] == "PKR"
    assert rows["Food"]["total"] == "8000.00"
    assert rows["Food"]["budget"] == "10000.00"
    assert rows["Food"]["percent_used"] == "80.00"
    assert rows["Food"]["previous_total"] == "1700.00"
    assert rows["Food"]["change"] == "6300.00"
    assert rows["Food"]["change_percent"] == "370.59"
    assert rows["Travel"]["total"] == "0.00"
    assert rows["Travel"]["previous_total"] == "100.00"
    assert rows["Travel"]["change"] == "-100.00"
    assert rows["Travel"]["change_percent"] == "-100.00"
    assert rows["Travel"]["percent_used"] is None  # no budget
    assert rows["Empty"]["total"] == "0.00" and rows["Empty"]["change_percent"] is None
    assert body["total"] == "8000.00"
    assert body["previous_total"] == "1800.00"


async def test_report_uses_the_rate_of_the_expense_date_not_todays(client, auth):
    await set_rates(RATES)
    food = await make_category(client, auth, "Food")
    await make_expense(client, auth, food["id"], "10.00", "USD", "2026-09-30")  # PKR is 0.01 on Sep 30 -> 1000
    await make_expense(client, auth, food["id"], "10.00", "USD", "2026-10-01")  # PKR is 0.005 on Oct 1 -> 2000
    sep = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 9}, headers=auth)).json()
    octo = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 10}, headers=auth)).json()
    assert sep["total"] == "1000.00"
    assert octo["total"] == "2000.00"


async def test_currency_without_any_rate_is_counted_not_hidden(client, auth):
    await set_rates(RATES)
    food = await make_category(client, auth, "Food")
    await make_expense(client, auth, food["id"], "100.00", "PKR", "2026-10-05")
    await make_expense(client, auth, food["id"], "500.00", "JPY", "2026-10-06")  # we have no JPY rates
    row = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 10}, headers=auth)
           ).json()["categories"][0]
    assert row["total"] == "100.00"
    assert row["unconverted_expenses"] == 1


async def test_report_is_in_the_users_base_currency(client):
    await set_rates(RATES)
    aed_user = await auth_headers(client, "dubai@example.com", "AED")
    cat = await make_category(client, aed_user, "Food")
    await make_expense(client, aed_user, cat["id"], "100.00", "PKR", "2026-09-10")  # 100 * 0.01 = 1 USD / 0.25 = 4 AED
    row = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 9}, headers=aed_user)
           ).json()["categories"][0]
    assert row["total"] == "4.00"


async def test_report_only_counts_my_data(client, auth, bob):
    await set_rates(RATES)
    mine = await make_category(client, auth, "Food")
    theirs = await make_category(client, bob, "Food")
    await make_expense(client, auth, mine["id"], "100.00", "PKR", "2026-09-10")
    await make_expense(client, bob, theirs["id"], "700.00", "PKR", "2026-09-10")
    body = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 9}, headers=auth)).json()
    assert body["total"] == "100.00"
    assert len(body["categories"]) == 1


async def test_report_january_looks_back_to_december(client, auth):
    await set_rates([("USD", "2025-12-01", "1"), ("PKR", "2025-12-01", "1")])
    cat = await make_category(client, auth, "Food")
    await make_expense(client, auth, cat["id"], "50.00", "PKR", "2025-12-20")
    await make_expense(client, auth, cat["id"], "80.00", "PKR", "2026-01-05")
    row = (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 1}, headers=auth)
           ).json()["categories"][0]
    assert row["previous_total"] == "50.00"
    assert row["total"] == "80.00"
    assert row["change"] == "30.00"


async def test_report_validates_year_and_month(client, auth):
    for params in ({"year": 2026, "month": 13}, {"year": 2026, "month": 0}, {"year": 1900, "month": 5}, {"month": 5}):
        r = await client.get("/api/v1/reports/monthly", params=params, headers=auth)
        assert r.status_code == 422


async def test_report_needs_a_token(client):
    assert (await client.get("/api/v1/reports/monthly", params={"year": 2026, "month": 10})).status_code == 401


async def test_categories_list_shows_this_months_spend_against_budget(client, auth):
    await set_rates([("USD", "2020-01-01", "1"), ("PKR", "2020-01-01", "0.01")])  # old rates: the fallback is used
    today = datetime.now(timezone.utc).date()
    last_month = (today.replace(day=1) - timedelta(days=1)).isoformat()
    food = await make_category(client, auth, "Food", "1000.00")
    await make_category(client, auth, "Other")
    await make_expense(client, auth, food["id"], "250.00", "PKR", today.isoformat())
    await make_expense(client, auth, food["id"], "1.00", "USD", today.isoformat())  # 1 / 0.01 = 100 PKR
    await make_expense(client, auth, food["id"], "999.00", "PKR", last_month)  # not this month

    r = await client.get("/api/v1/categories", headers=auth)
    assert r.status_code == 200
    rows = {c["name"]: c for c in r.json()}
    assert rows["Food"]["spent_this_month"] == "350.00"
    assert rows["Food"]["percent_used"] == "35.00"
    assert rows["Food"]["monthly_budget"] == "1000.00"
    assert rows["Other"]["spent_this_month"] == "0.00"
    assert rows["Other"]["percent_used"] is None


async def test_migration_seeds_90_days_of_rates_for_four_currencies(client):
    cfg = Config("alembic.ini")
    # go back one migration and forward again: the seed runs inside the upgrade
    await asyncio.to_thread(command.downgrade, cfg, "0002")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT currency, COUNT(*), MIN(valid_on), MAX(valid_on) FROM exchange_rates GROUP BY currency ORDER BY 1"
        ))).all()
    assert [r[0] for r in rows] == ["AED", "EUR", "PKR", "USD"]
    assert all(r[1] == 90 for r in rows)
    assert all((r[3] - r[2]).days == 89 for r in rows)
    assert all(r[3] == datetime.now().date() for r in rows)
