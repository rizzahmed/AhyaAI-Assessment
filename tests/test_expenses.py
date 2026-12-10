import pytest

from tests.conftest import make_category, make_expense


async def test_create_and_get_expense(client, auth):
    cat = await make_category(client, auth)
    created = await make_expense(client, auth, cat["id"], "12.50", "AED", "2026-12-03", "lunch")
    assert created["amount"] == "12.50"
    assert created["version"] == 1
    r = await client.get(f"/api/v1/expenses/{created['id']}", headers=auth)
    assert r.status_code == 200
    assert r.json() == created


@pytest.mark.parametrize("amount", ["0", "-5", "1.234", "abc", "99999999999999.99"])
async def test_bad_amounts_are_rejected(client, auth, amount):
    cat = await make_category(client, auth)
    r = await client.post("/api/v1/expenses", headers=auth, json={
        "category_id": cat["id"], "amount": amount, "currency": "PKR", "spent_on": "2026-12-01"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_bad_currency_is_rejected(client, auth):
    cat = await make_category(client, auth)
    r = await client.post("/api/v1/expenses", headers=auth, json={
        "category_id": cat["id"], "amount": "5", "currency": "pkr", "spent_on": "2026-12-01"})
    assert r.status_code == 422


async def test_other_users_expense_is_404(client, auth, bob):
    cat = await make_category(client, auth)
    expense = await make_expense(client, auth, cat["id"])
    assert (await client.get(f"/api/v1/expenses/{expense['id']}", headers=bob)).status_code == 404
    assert (await client.delete(f"/api/v1/expenses/{expense['id']}", headers=bob)).status_code == 404
    # and it is still there for the owner
    assert (await client.get(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 200


async def test_cannot_use_another_users_category(client, auth, bob):
    bobs_cat = await make_category(client, bob, "Bob stuff")
    r = await client.post("/api/v1/expenses", headers=auth, json={
        "category_id": bobs_cat["id"], "amount": "5", "currency": "PKR", "spent_on": "2026-12-01"})
    assert r.status_code == 404


async def test_delete_expense(client, auth):
    cat = await make_category(client, auth)
    expense = await make_expense(client, auth, cat["id"])
    assert (await client.delete(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 204
    assert (await client.get(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 404
    assert (await client.delete(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 404


async def test_list_filters(client, auth):
    food = await make_category(client, auth, "Food")
    travel = await make_category(client, auth, "Travel")
    await make_expense(client, auth, food["id"], "10.00", "PKR", "2026-12-01", "Lunch at cafe")
    await make_expense(client, auth, food["id"], "50.00", "AED", "2026-12-05", "Dinner 100% great")
    await make_expense(client, auth, travel["id"], "200.00", "PKR", "2026-12-09", "Taxi_ride")

    async def ids(**params):
        r = await client.get("/api/v1/expenses", params=params, headers=auth)
        assert r.status_code == 200, r.text
        return [e["description"] for e in r.json()["items"]]

    assert await ids() == ["Taxi_ride", "Dinner 100% great", "Lunch at cafe"]  # newest first
    assert await ids(category_id=food["id"]) == ["Dinner 100% great", "Lunch at cafe"]
    assert await ids(date_from="2026-12-05") == ["Taxi_ride", "Dinner 100% great"]
    assert await ids(date_to="2026-12-05") == ["Dinner 100% great", "Lunch at cafe"]
    assert await ids(min_amount="20", max_amount="100") == ["Dinner 100% great"]
    assert await ids(currency="AED") == ["Dinner 100% great"]
    assert await ids(q="cafe") == ["Lunch at cafe"]
    assert await ids(q="CAFE") == ["Lunch at cafe"]  # case-insensitive
    assert await ids(q="100%") == ["Dinner 100% great"]  # % is searched literally, not as a wildcard
    assert await ids(q="_") == ["Taxi_ride"]  # same for _


async def test_list_only_shows_my_expenses(client, auth, bob):
    mine = await make_category(client, auth)
    theirs = await make_category(client, bob)
    await make_expense(client, auth, mine["id"], description="mine")
    await make_expense(client, bob, theirs["id"], description="theirs")
    r = await client.get("/api/v1/expenses", headers=auth)
    assert [e["description"] for e in r.json()["items"]] == ["mine"]


async def test_pagination_walks_all_rows_in_order(client, auth):
    cat = await make_category(client, auth)
    for i in range(7):  # several rows share a date, so the id tie-break is tested too
        await make_expense(client, auth, cat["id"], f"{i + 1}.00", spent_on=f"2026-12-0{1 + i // 3}")

    seen, cursor = [], None
    while True:
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        page = (await client.get("/api/v1/expenses", params=params, headers=auth)).json()
        seen += page["items"]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 7
    assert len({e["id"] for e in seen}) == 7  # no duplicates
    assert [(e["spent_on"], e["id"]) for e in seen] == sorted(((e["spent_on"], e["id"]) for e in seen), reverse=True)


async def test_pagination_is_stable_while_rows_are_added(client, auth):
    cat = await make_category(client, auth)
    original = [(await make_expense(client, auth, cat["id"], spent_on="2026-12-05"))["id"] for _ in range(6)]

    first = (await client.get("/api/v1/expenses", params={"limit": 3}, headers=auth)).json()
    # between the two page requests: one new row at the top, one older row, and one with the same date
    await make_expense(client, auth, cat["id"], spent_on="2026-12-20")
    await make_expense(client, auth, cat["id"], spent_on="2026-11-01")
    await make_expense(client, auth, cat["id"], spent_on="2026-12-05")
    second = (await client.get("/api/v1/expenses", params={"limit": 3, "cursor": first["next_cursor"]},
                               headers=auth)).json()

    got = [e["id"] for e in first["items"] + second["items"]]
    assert len(got) == len(set(got))  # nothing repeated
    assert sorted(got, reverse=True) == got
    assert set(got) == set(original)  # nothing from the original 6 was skipped (and the new rows did not shift it)


async def test_last_page_has_no_cursor(client, auth):
    cat = await make_category(client, auth)
    await make_expense(client, auth, cat["id"])
    page = (await client.get("/api/v1/expenses", headers=auth)).json()
    assert page["next_cursor"] is None


async def test_bad_cursor_is_400(client, auth):
    r = await client.get("/api/v1/expenses", params={"cursor": "garbage"}, headers=auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_cursor"


async def test_bad_limit_is_422(client, auth):
    assert (await client.get("/api/v1/expenses", params={"limit": 0}, headers=auth)).status_code == 422
    assert (await client.get("/api/v1/expenses", params={"limit": 1000}, headers=auth)).status_code == 422
