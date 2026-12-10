import asyncio

from sqlalchemy import text

from app.db import engine
from app.services import importer
from tests.conftest import make_category

HEADER = "date,amount,currency,category,description\n"


async def upload(client, headers, content: str, name="expenses.csv"):
    return await client.post("/api/v1/expenses/import", headers=headers,
                             files={"file": (name, content.encode(), "text/csv")})


async def wait_for_job(client, headers, job_id):
    for _ in range(300):
        job = (await client.get(f"/api/v1/imports/{job_id}", headers=headers)).json()
        if job["status"] in ("completed", "failed"):
            return job
        await asyncio.sleep(0.05)
    raise AssertionError("import did not finish")


async def count(client, headers):
    return len((await client.get("/api/v1/expenses", params={"limit": 100}, headers=headers)).json()["items"])


async def test_good_and_bad_rows_are_counted(client, auth):
    await make_category(client, auth, "Food")
    csv_text = HEADER + (
        "2026-12-01,10.50,PKR,Food,lunch\n"          # row 1 ok
        "2026-12-02,abc,PKR,Food,bad amount\n"        # row 2 bad
        "2026-12-03,20.00,PKR,Food,\n"                # row 3 ok
        "not-a-date,5.00,PKR,Food,bad date\n"         # row 4 bad
        "2026-12-04,5.00,PKR,Nope,bad category\n"     # row 5 bad
        "2026-12-05,5.00,PK1,Food,bad currency\n"     # row 6 bad
        "2026-12-06,-5.00,PKR,Food,negative\n"        # row 7 bad
        "2026-12-07,1.234,PKR,Food,too many decimals\n"  # row 8 bad
    )
    r = await upload(client, auth, csv_text)
    assert r.status_code == 202
    job = await wait_for_job(client, auth, r.json()["job_id"])
    assert job["status"] == "completed"
    assert (job["total_rows"], job["rows_done"], job["rows_failed"]) == (8, 2, 6)
    assert [e["row"] for e in job["errors"]] == [2, 4, 5, 6, 7, 8]
    assert "amount" in job["errors"][0]["error"]
    assert await count(client, auth) == 2


async def test_same_file_twice_creates_no_duplicates(client, auth):
    await make_category(client, auth, "Food")
    content = HEADER + "2026-12-01,10.00,PKR,Food,a\n2026-12-02,11.00,PKR,Food,b\n"
    first = await upload(client, auth, content)
    await wait_for_job(client, auth, first.json()["job_id"])
    second = await upload(client, auth, content)
    assert second.status_code == 202
    assert second.json()["job_id"] == first.json()["job_id"] and second.json()["duplicate"] is True
    assert await count(client, auth) == 2


async def test_two_uploads_at_the_same_moment_create_one_job(client, auth):
    await make_category(client, auth, "Food")
    content = HEADER + "2026-12-01,10.00,PKR,Food,a\n"
    results = await asyncio.gather(*[upload(client, auth, content) for _ in range(3)])
    assert len({r.json()["job_id"] for r in results}) == 1
    await wait_for_job(client, auth, results[0].json()["job_id"])
    assert await count(client, auth) == 1


async def test_a_failed_import_can_be_restarted_without_duplicates(client, auth):
    await make_category(client, auth, "Food")
    content = HEADER + "2026-12-01,10.00,PKR,Food,a\n2026-12-02,11.00,PKR,Food,b\n"
    first = await upload(client, auth, content)
    job_id = first.json()["job_id"]
    await wait_for_job(client, auth, job_id)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE import_jobs SET status = 'failed'"))
    again = await upload(client, auth, content)
    assert again.json()["job_id"] == job_id and again.json()["duplicate"] is False
    job = await wait_for_job(client, auth, job_id)
    assert job["status"] == "completed"
    assert await count(client, auth) == 2


async def test_a_big_file_is_imported_in_batches(client, auth, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "import_batch_size", 100)
    await make_category(client, auth, "Food")
    rows = "".join(f"2026-12-{(i % 28) + 1:02d},{i + 1}.00,PKR,Food,row {i}\n" for i in range(1050))
    r = await upload(client, auth, HEADER + rows)
    job = await wait_for_job(client, auth, r.json()["job_id"])
    assert (job["total_rows"], job["rows_done"], job["rows_failed"]) == (1050, 1050, 0)
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM expenses"))).scalar_one() == 1050


async def test_missing_columns_are_422(client, auth):
    r = await upload(client, auth, "date,amount\n2026-12-01,5\n")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_csv"


async def test_too_many_rows_is_413(client, auth, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "import_max_rows", 5)
    await make_category(client, auth, "Food")
    rows = "".join("2026-12-01,1.00,PKR,Food,x\n" for _ in range(20))
    assert (await upload(client, auth, HEADER + rows)).status_code == 413


async def test_jobs_are_private(client, auth, bob):
    await make_category(client, auth, "Food")
    r = await upload(client, auth, HEADER + "2026-12-01,1.00,PKR,Food,x\n")
    job_id = r.json()["job_id"]
    await wait_for_job(client, auth, job_id)
    assert (await client.get(f"/api/v1/imports/{job_id}", headers=bob)).status_code == 404
    assert (await client.get("/api/v1/imports/99999", headers=auth)).status_code == 404
    assert (await client.post("/api/v1/expenses/import",
                              files={"file": ("a.csv", b"x", "text/csv")})).status_code == 401


async def test_category_names_ignore_case_and_users_only_see_their_own(client, auth, bob):
    await make_category(client, auth, "Food")
    await make_category(client, bob, "Fuel")
    r = await upload(client, auth, HEADER + "2026-12-01,1.00,PKR,food,ok\n2026-12-01,1.00,PKR,Fuel,not mine\n")
    job = await wait_for_job(client, auth, r.json()["job_id"])
    assert (job["rows_done"], job["rows_failed"]) == (1, 1)


async def test_imported_rows_create_outbox_events(client, auth):
    await make_category(client, auth, "Food", budget="10.00")
    r = await upload(client, auth, HEADER + "2026-12-01,10.00,PKR,Food,x\n")
    await wait_for_job(client, auth, r.json()["job_id"])
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM outbox_events"))).scalar_one() == 1


async def test_validate_row_edge_cases():
    cats = {"food": 1}
    assert importer.validate_row({"date": "2026-01-01", "amount": "1", "currency": "USD", "category": "Food"}, cats)[0]
    assert importer.validate_row({"date": "", "amount": "1", "currency": "USD", "category": "Food"}, cats)[0] is None
    assert importer.validate_row({"date": "x", None: ["extra"]}, cats)[1] == "too many columns"


async def test_stale_job_is_failed_by_the_worker(client, auth):
    from app.worker import fail_stale_imports

    await make_category(client, auth, "Food")
    r = await upload(client, auth, HEADER + "2026-12-01,1.00,PKR,Food,x\n")
    job_id = r.json()["job_id"]
    await wait_for_job(client, auth, job_id)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE import_jobs SET status='running', updated_at = now() - interval '1 hour'"))
    await fail_stale_imports()
    assert (await client.get(f"/api/v1/imports/{job_id}", headers=auth)).json()["status"] == "failed"
