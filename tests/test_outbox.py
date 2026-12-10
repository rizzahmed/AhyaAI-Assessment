import asyncio

from sqlalchemy import text

from app.db import engine
from app.worker import create_alerts, process_outbox
from tests.conftest import make_category, make_expense

MONTH = "2026-12-01"


async def scalar(sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def notifications(client, headers):
    return (await client.get("/api/v1/notifications", headers=headers)).json()["items"]


async def run_worker():
    while await process_outbox():
        pass


async def test_creating_an_expense_writes_an_outbox_event(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "10.00", "PKR", f"{MONTH}")
    assert await scalar("SELECT count(*) FROM outbox_events WHERE processed_at IS NULL") == 1


async def test_alert_at_80_percent_then_at_100(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "50.00", "PKR", MONTH)
    await run_worker()
    assert await notifications(client, auth) == []

    await make_expense(client, auth, cat["id"], "30.00", "PKR", MONTH)  # 80%
    await run_worker()
    assert [n["level"] for n in await notifications(client, auth)] == [80]

    await make_expense(client, auth, cat["id"], "25.00", "PKR", MONTH)  # 105%
    await run_worker()
    items = await notifications(client, auth)
    assert [n["level"] for n in items] == [100, 80]  # newest first
    assert items[0]["month"] == MONTH and items[0]["category_id"] == cat["id"]


async def test_one_expense_that_jumps_over_both_levels_creates_two_alerts(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "120.00", "PKR", MONTH)
    await run_worker()
    assert sorted(n["level"] for n in await notifications(client, auth)) == [80, 100]


async def test_alerts_are_not_repeated_by_more_expenses_or_a_second_run(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "90.00", "PKR", MONTH)
    await run_worker()
    await make_expense(client, auth, cat["id"], "1.00", "PKR", MONTH)
    await run_worker()
    assert len(await notifications(client, auth)) == 1


async def test_same_event_processed_twice_gives_one_notification(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "90.00", "PKR", MONTH)
    await run_worker()
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE outbox_events SET processed_at = NULL"))  # the same event comes again
    await run_worker()
    assert len(await notifications(client, auth)) == 1


async def test_two_workers_at_the_same_time_give_one_notification(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    for _ in range(5):
        await make_expense(client, auth, cat["id"], "20.00", "PKR", MONTH)
    await asyncio.gather(*[run_worker() for _ in range(4)])
    assert len(await notifications(client, auth)) == 2  # 80 and 100, once each
    assert await scalar("SELECT count(*) FROM outbox_events WHERE processed_at IS NULL") == 0


async def test_create_alerts_called_directly_twice_is_still_once(client, auth):
    from datetime import date

    from app.db import SessionLocal

    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "100.00", "PKR", MONTH)
    async with SessionLocal() as session:
        for _ in range(2):
            await create_alerts(session, 1, cat["id"], date(2026, 12, 1))
        await session.commit()
    assert len(await notifications(client, auth)) == 2


async def test_category_without_budget_never_alerts(client, auth):
    cat = await make_category(client, auth)
    await make_expense(client, auth, cat["id"], "9999.00", "PKR", MONTH)
    await run_worker()
    assert await notifications(client, auth) == []


async def test_alerts_are_per_month(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "100.00", "PKR", "2026-11-05")
    await make_expense(client, auth, cat["id"], "100.00", "PKR", "2026-12-05")
    await run_worker()
    assert len(await notifications(client, auth)) == 4


async def test_editing_and_deleting_emit_events_and_alerts_stay(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    e = await make_expense(client, auth, cat["id"], "90.00", "PKR", MONTH)
    await run_worker()
    assert len(await notifications(client, auth)) == 1

    await client.patch(f"/api/v1/expenses/{e['id']}", headers={**auth, "If-Match": '"1"'}, json={"amount": "10.00"})
    assert await scalar("SELECT count(*) FROM outbox_events WHERE processed_at IS NULL") == 1
    await run_worker()
    await client.delete(f"/api/v1/expenses/{e['id']}", headers=auth)
    await run_worker()
    assert len(await notifications(client, auth)) == 1  # an alert is a fact about the past: it is never taken back

    await make_expense(client, auth, cat["id"], "85.00", "PKR", MONTH)  # climbs to 85% again: no second 80% alert
    await run_worker()
    assert len(await notifications(client, auth)) == 1


async def test_moving_an_expense_to_another_month_checks_both_months(client, auth):
    cat = await make_category(client, auth, budget="100.00")
    e = await make_expense(client, auth, cat["id"], "10.00", "PKR", "2026-11-05")
    await run_worker()
    await client.patch(f"/api/v1/expenses/{e['id']}", headers={**auth, "If-Match": '"1"'},
                       json={"amount": "95.00", "spent_on": "2026-12-05"})
    assert await scalar("SELECT count(*) FROM outbox_events WHERE processed_at IS NULL") == 2


async def test_a_failing_event_is_retried_then_parked(client, auth, monkeypatch):
    from app import worker

    async def boom(*args, **kwargs):
        raise RuntimeError("database hiccup")

    cat = await make_category(client, auth, budget="100.00")
    await make_expense(client, auth, cat["id"], "90.00", "PKR", MONTH)
    monkeypatch.setattr(worker, "create_alerts", boom)
    for _ in range(5):
        await process_outbox()
    assert await scalar("SELECT attempts FROM outbox_events") == 5
    assert "hiccup" in await scalar("SELECT last_error FROM outbox_events")
    assert await scalar("SELECT processed_at IS NOT NULL FROM outbox_events")  # parked, not retried forever
    assert await process_outbox() == 0


async def test_notifications_are_private_and_paginated(client, auth, bob):
    for i in range(3):
        cat = await make_category(client, auth, f"C{i}", budget="10.00")
        await make_expense(client, auth, cat["id"], "10.00", "PKR", MONTH)
    await run_worker()
    page = (await client.get("/api/v1/notifications", params={"limit": 4}, headers=auth)).json()
    assert len(page["items"]) == 4 and page["next_cursor"]
    rest = (await client.get("/api/v1/notifications", params={"limit": 4, "cursor": page["next_cursor"]},
                             headers=auth)).json()
    assert len(rest["items"]) == 2 and rest["next_cursor"] is None
    assert await notifications(client, bob) == []
    assert (await client.get("/api/v1/notifications", params={"cursor": "x"}, headers=auth)).status_code == 400
    assert (await client.get("/api/v1/notifications")).status_code == 401


async def test_housekeeping_jobs_run(client, auth):
    from app.worker import fail_stale_imports, purge_idempotency_keys

    await purge_idempotency_keys()
    await fail_stale_imports()
