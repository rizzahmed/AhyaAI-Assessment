import os
import socket
import tempfile
from datetime import date
from decimal import Decimal

from dotenv import dotenv_values

# TEST_DATABASE_URL comes from the environment or from .env. Tests wipe every table before each test,
# so we refuse to run unless the database name ends with "_test".
_test_db = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
if not _test_db or not _test_db.split("?")[0].endswith("_test"):
    raise SystemExit("Set TEST_DATABASE_URL in .env to a database whose name ends with _test "
                     "(for example .../expenses_test). Tests delete all data in it.")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_s3_port = _free_port()

# Must be set before the app is imported. Tests use their own database, never the dev one,
# and a fake S3 (moto) on a local port, never the real AWS.
os.environ["DATABASE_URL"] = _test_db
os.environ["S3_ENDPOINT_URL"] = f"http://127.0.0.1:{_s3_port}"
os.environ["S3_BUCKET"] = "test-receipts"
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
os.environ["IMPORT_TMP_DIR"] = os.path.join(tempfile.gettempdir(), "expense-imports-test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production-use-only")

import boto3  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402
from app.main import app  # noqa: E402
from app.redis_client import get_redis  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    """Build the schema with the real Alembic migrations, so migrations get tested too."""
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session", autouse=True)
def s3_server():
    """A fake S3 (moto) running in this process. Tests never talk to real AWS."""
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=_s3_port, verbose=False)
    server.start()
    yield
    server.stop()


@pytest.fixture(autouse=True)
def clean_s3(s3_server):
    url = os.environ["S3_ENDPOINT_URL"]
    httpx.post(f"{url}/moto-api/reset")  # forget everything from the previous test
    boto3.client("s3", endpoint_url=url, region_name="us-east-1").create_bucket(Bucket=os.environ["S3_BUCKET"])


@pytest.fixture(autouse=True)
async def clean_state():
    """Every test starts with empty tables and an empty Redis."""
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE users, outbox_events, storage_cleanup RESTART IDENTITY CASCADE"))
    await get_redis().flushdb()


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


PASSWORD = "correct-horse-battery"


async def register(client, email="alice@example.com", currency="PKR"):
    return await client.post("/api/v1/auth/register",
                             json={"email": email, "password": PASSWORD, "base_currency": currency})


async def login(client, email="alice@example.com", password=PASSWORD):
    return await client.post("/api/v1/auth/login", json={"email": email, "password": password})


@pytest.fixture
async def tokens(client):
    """Registers alice and returns her token pair."""
    await register(client)
    return (await login(client)).json()


async def auth_headers(client, email="alice@example.com", currency="PKR"):
    """Registers a user, logs in, and returns the Authorization header."""
    await register(client, email, currency)
    token = (await login(client, email)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def auth(client):
    return await auth_headers(client)


@pytest.fixture
async def bob(client):
    return await auth_headers(client, "bob@example.com")


async def make_category(client, headers, name="Food", budget=None):
    body = {"name": name}
    if budget is not None:
        body["monthly_budget"] = budget
    r = await client.post("/api/v1/categories", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def make_expense(client, headers, category_id, amount="10.00", currency="PKR",
                       spent_on="2026-12-01", description=None):
    body = {"category_id": category_id, "amount": amount, "currency": currency, "spent_on": spent_on}
    if description is not None:
        body["description"] = description
    r = await client.post("/api/v1/expenses", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def set_rates(rows):
    """Replaces all exchange rates with the given (currency, 'YYYY-MM-DD', rate_to_usd) rows."""
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM exchange_rates"))
        for currency, valid_on, rate in rows:
            await conn.execute(
                text("INSERT INTO exchange_rates (currency, valid_on, rate_to_usd) VALUES (:c, :d, :r)"),
                {"c": currency, "d": date.fromisoformat(valid_on), "r": Decimal(rate)},
            )
