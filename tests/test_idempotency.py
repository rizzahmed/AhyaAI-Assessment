import asyncio

from sqlalchemy import text

from app.db import engine
from tests.conftest import auth_headers, make_category

BODY = {"amount": "42.00", "currency": "PKR", "spent_on": "2026-12-01", "description": "bus"}


async def post(client, headers, category_id, key=None, **override):
    h = {**headers, **({"Idempotency-Key": key} if key else {})}
    return await client.post("/api/v1/expenses", headers=h, json={**BODY, "category_id": category_id, **override})


async def count(client, headers):
    return len((await client.get("/api/v1/expenses", params={"limit": 100}, headers=headers)).json()["items"])


async def test_same_key_and_body_returns_the_first_response(client, auth):
    cat = await make_category(client, auth)
    first = await post(client, auth, cat["id"], "key-1")
    second = await post(client, auth, cat["id"], "key-1")
    assert first.status_code == second.status_code == 201
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.headers["ETag"] == first.headers["ETag"]
    assert await count(client, auth) == 1


async def test_same_key_with_a_different_body_is_422(client, auth):
    cat = await make_category(client, auth)
    await post(client, auth, cat["id"], "key-1")
    r = await post(client, auth, cat["id"], "key-1", amount="43.00")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "idempotency_key_reuse"
    assert await count(client, auth) == 1


async def test_parallel_requests_with_the_same_key_create_one_expense(client, auth):
    cat = await make_category(client, auth)
    results = await asyncio.gather(*[post(client, auth, cat["id"], "race-key") for _ in range(8)])
    assert all(r.status_code == 201 for r in results)
    assert len({r.json()["id"] for r in results}) == 1  # every caller got the same expense
    assert await count(client, auth) == 1


async def test_parallel_requests_with_the_same_key_but_different_bodies(client, auth):
    cat = await make_category(client, auth)
    results = await asyncio.gather(
        post(client, auth, cat["id"], "race-key", amount="1.00"),
        post(client, auth, cat["id"], "race-key", amount="2.00"),
    )
    assert sorted(r.status_code for r in results) == [201, 422]
    assert await count(client, auth) == 1


async def test_without_a_key_every_request_creates_an_expense(client, auth):
    cat = await make_category(client, auth)
    await post(client, auth, cat["id"])
    await post(client, auth, cat["id"])
    assert await count(client, auth) == 2


async def test_two_users_can_use_the_same_key(client, auth, bob):
    mine, theirs = await make_category(client, auth), await make_category(client, bob)
    a = await post(client, auth, mine["id"], "same-key")
    b = await post(client, bob, theirs["id"], "same-key")
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]


async def test_a_failed_request_does_not_burn_the_key(client, auth):
    cat = await make_category(client, auth)
    assert (await post(client, auth, 99999, "key-1")).status_code == 404  # category does not exist
    ok = await post(client, auth, cat["id"], "key-1")  # the retry with the same key can still succeed
    assert ok.status_code == 201


async def test_keys_expire_after_24_hours(client, auth):
    cat = await make_category(client, auth)
    first = await post(client, auth, cat["id"], "old-key")
    async with engine.begin() as conn:  # pretend the key was created 25 hours ago
        row = (await conn.execute(text(
            "UPDATE idempotency_keys SET expires_at = now() - interval '1 hour' WHERE key = 'old-key' "
            "RETURNING expires_at - created_at"))).one()
    assert (await post(client, auth, cat["id"], "old-key")).json()["id"] != first.json()["id"]  # a new expense
    async with engine.connect() as conn:  # and the new key row lives another 24 hours
        hours = (await conn.execute(text(
            "SELECT extract(epoch FROM expires_at - now()) / 3600 FROM idempotency_keys WHERE key = 'old-key'"
        ))).scalar_one()
    assert 23.9 < hours <= 24


async def test_key_is_stored_for_24_hours(client, auth):
    cat = await make_category(client, auth)
    await post(client, auth, cat["id"], "k")
    async with engine.connect() as conn:
        hours = (await conn.execute(text(
            "SELECT extract(epoch FROM expires_at - created_at) / 3600 FROM idempotency_keys"))).scalar_one()
    assert round(hours) == 24


async def test_empty_key_is_rejected(client, auth):
    cat = await make_category(client, auth)
    r = await client.post("/api/v1/expenses", headers={**auth, "Idempotency-Key": ""},
                          json={**BODY, "category_id": cat["id"]})
    assert r.status_code == 422
