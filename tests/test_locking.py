import asyncio

from tests.conftest import make_category, make_expense


async def make(client, auth):
    cat = await make_category(client, auth)
    return cat, await make_expense(client, auth, cat["id"], "10.00", "PKR", "2026-12-01", "tea")


async def test_get_returns_an_etag_from_the_version(client, auth):
    _, expense = await make(client, auth)
    r = await client.get(f"/api/v1/expenses/{expense['id']}", headers=auth)
    assert r.headers["ETag"] == '"1"'


async def test_patch_changes_fields_and_bumps_the_version(client, auth):
    _, expense = await make(client, auth)
    r = await client.patch(f"/api/v1/expenses/{expense['id']}", headers={**auth, "If-Match": '"1"'},
                           json={"amount": "25.50", "description": "coffee"})
    assert r.status_code == 200
    body = r.json()
    assert (body["amount"], body["description"], body["version"]) == ("25.50", "coffee", 2)
    assert body["currency"] == "PKR" and body["spent_on"] == "2026-12-01"  # untouched fields stay
    assert r.headers["ETag"] == '"2"'
    assert body["updated_at"] >= body["created_at"]


async def test_patch_without_if_match_is_428(client, auth):
    _, expense = await make(client, auth)
    r = await client.patch(f"/api/v1/expenses/{expense['id']}", headers=auth, json={"amount": "5"})
    assert r.status_code == 428
    assert r.json()["error"]["code"] == "precondition_required"


async def test_patch_with_old_version_is_412_and_changes_nothing(client, auth):
    _, expense = await make(client, auth)
    url = f"/api/v1/expenses/{expense['id']}"
    assert (await client.patch(url, headers={**auth, "If-Match": '"1"'}, json={"amount": "11"})).status_code == 200
    stale = await client.patch(url, headers={**auth, "If-Match": '"1"'}, json={"amount": "99"})
    assert stale.status_code == 412
    assert stale.json()["error"]["code"] == "version_conflict"
    assert (await client.get(url, headers=auth)).json()["amount"] == "11.00"


async def test_weak_etag_and_bad_etag(client, auth):
    _, expense = await make(client, auth)
    url = f"/api/v1/expenses/{expense['id']}"
    assert (await client.patch(url, headers={**auth, "If-Match": 'W/"1"'}, json={"amount": "11"})).status_code == 200
    assert (await client.patch(url, headers={**auth, "If-Match": "banana"}, json={"amount": "11"})).status_code == 400


async def test_two_parallel_patches_with_the_same_etag_one_wins_one_gets_412(client, auth):
    _, expense = await make(client, auth)
    url = f"/api/v1/expenses/{expense['id']}"
    headers = {**auth, "If-Match": '"1"'}
    results = await asyncio.gather(
        client.patch(url, headers=headers, json={"amount": "100.00"}),
        client.patch(url, headers=headers, json={"amount": "200.00"}),
    )
    assert sorted(r.status_code for r in results) == [200, 412]
    winner = next(r for r in results if r.status_code == 200).json()
    final = (await client.get(url, headers=auth)).json()
    assert final["version"] == 2  # exactly one update happened
    assert final["amount"] == winner["amount"]  # and the second request did not overwrite it


async def test_patch_validation(client, auth):
    _, expense = await make(client, auth)
    url = f"/api/v1/expenses/{expense['id']}"
    h = {**auth, "If-Match": '"1"'}
    assert (await client.patch(url, headers=h, json={})).status_code == 422
    assert (await client.patch(url, headers=h, json={"amount": "0"})).status_code == 422
    assert (await client.patch(url, headers=h, json={"amount": "1.234"})).status_code == 422
    assert (await client.patch(url, headers=h, json={"amount": None})).status_code == 422
    assert (await client.patch(url, headers=h, json={"description": None})).status_code == 200  # may be cleared


async def test_patch_other_users_expense_is_404(client, auth, bob):
    _, expense = await make(client, auth)
    r = await client.patch(f"/api/v1/expenses/{expense['id']}", headers={**bob, "If-Match": '"1"'},
                           json={"amount": "5"})
    assert r.status_code == 404
    assert (await client.patch("/api/v1/expenses/99999", headers={**auth, "If-Match": '"1"'},
                               json={"amount": "5"})).status_code == 404


async def test_patch_cannot_move_to_another_users_category(client, auth, bob):
    _, expense = await make(client, auth)
    bobs = await make_category(client, bob, "Bob")
    r = await client.patch(f"/api/v1/expenses/{expense['id']}", headers={**auth, "If-Match": '"1"'},
                           json={"category_id": bobs["id"]})
    assert r.status_code == 404
