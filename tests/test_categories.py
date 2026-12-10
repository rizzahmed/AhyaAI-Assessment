from tests.conftest import make_category


async def test_endpoints_need_a_token(client):
    r = await client.get("/api/v1/categories")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_token"


async def test_bad_token_is_401(client):
    r = await client.get("/api/v1/expenses", headers={"Authorization": "Bearer not-a-real-token"})
    assert r.status_code == 401


async def test_create_category_with_budget(client, auth):
    r = await client.post("/api/v1/categories", json={"name": "Food", "monthly_budget": "5000.00"}, headers=auth)
    assert r.status_code == 201
    assert r.json()["name"] == "Food"
    assert r.json()["monthly_budget"] == "5000.00"  # a string: money never becomes a float


async def test_duplicate_category_name_is_409_ignoring_case(client, auth):
    await make_category(client, auth, "Food")
    r = await client.post("/api/v1/categories", json={"name": "food"}, headers=auth)
    assert r.status_code == 409


async def test_two_users_can_use_the_same_category_name(client, auth, bob):
    await make_category(client, auth, "Food")
    await make_category(client, bob, "Food")


async def test_list_shows_only_my_categories(client, auth, bob):
    await make_category(client, auth, "Food")
    await make_category(client, bob, "Secret")
    r = await client.get("/api/v1/categories", headers=auth)
    assert [c["name"] for c in r.json()] == ["Food"]


async def test_category_rejects_bad_budget(client, auth):
    r = await client.post("/api/v1/categories", json={"name": "Food", "monthly_budget": "-5"}, headers=auth)
    assert r.status_code == 422
