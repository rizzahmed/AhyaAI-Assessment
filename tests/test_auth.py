from tests.conftest import PASSWORD, login, register


async def test_register_returns_user_without_password(client):
    r = await register(client, "Alice@Example.com")
    assert r.status_code == 201
    body = r.json()
    assert body["email"] == "alice@example.com"  # stored lower-case
    assert body["base_currency"] == "PKR"
    assert "password" not in body and "password_hash" not in body


async def test_register_duplicate_email_is_409(client):
    await register(client)
    r = await register(client, "ALICE@example.com")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "email_taken"


async def test_register_rejects_bad_input(client):
    short = await client.post("/api/v1/auth/register",
                              json={"email": "a@example.com", "password": "short", "base_currency": "PKR"})
    bad_currency = await client.post("/api/v1/auth/register",
                                     json={"email": "a@example.com", "password": PASSWORD, "base_currency": "pk"})
    bad_email = await client.post("/api/v1/auth/register",
                                  json={"email": "nope", "password": PASSWORD, "base_currency": "PKR"})
    assert short.status_code == bad_currency.status_code == bad_email.status_code == 422
    assert short.json()["error"]["code"] == "validation_error"


async def test_login_returns_both_tokens(client):
    await register(client)
    r = await login(client)
    assert r.status_code == 200
    body = r.json()
    assert body["access_token"] and body["refresh_token"]
    assert body["expires_in"] == 15 * 60


async def test_login_wrong_password_is_401(client):
    await register(client)
    r = await login(client, password="wrong-password")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_credentials"


async def test_login_unknown_email_is_401(client):
    r = await login(client, email="nobody@example.com")
    assert r.status_code == 401


async def test_refresh_gives_a_new_pair(client, tokens):
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 200
    assert r.json()["refresh_token"] != tokens["refresh_token"]


async def test_reusing_a_refresh_token_revokes_all_tokens(client, tokens):
    old = tokens["refresh_token"]
    first = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    new = first.json()["refresh_token"]
    assert first.status_code == 200

    reuse = await client.post("/api/v1/auth/refresh", json={"refresh_token": old})
    assert reuse.status_code == 401

    # the new token (which was never used) is dead too, because the old one was stolen
    after = await client.post("/api/v1/auth/refresh", json={"refresh_token": new})
    assert after.status_code == 401


async def test_unknown_refresh_token_is_401(client):
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": "x" * 40})
    assert r.status_code == 401


async def test_logout_revokes_the_refresh_token(client, tokens):
    out = await client.post("/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert out.status_code == 204
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 401


async def test_sixth_failed_login_is_429_with_retry_after(client):
    await register(client)
    for _ in range(5):
        r = await login(client, password="wrong-password")
        assert r.status_code == 401
    r = await login(client, password="wrong-password")
    assert r.status_code == 429
    assert 0 < int(r.headers["Retry-After"]) <= 15 * 60
    assert r.json()["error"]["code"] == "too_many_attempts"


async def test_rate_limit_is_per_email(client):
    await register(client)
    for _ in range(6):
        await login(client, password="wrong-password")
    other = await login(client, email="someone-else@example.com")
    assert other.status_code == 401  # not 429: a different email has its own counter


async def test_successful_login_resets_the_counter(client):
    await register(client)
    for _ in range(4):
        await login(client, password="wrong-password")
    assert (await login(client)).status_code == 200
    for _ in range(5):
        assert (await login(client, password="wrong-password")).status_code == 401


async def test_login_still_works_when_redis_is_down(client, auth, monkeypatch):
    from app import redis_client

    def broken():
        raise redis_client.RedisError("redis is down")

    monkeypatch.setattr(redis_client, "get_redis", broken)
    r = await login(client)
    assert r.status_code == 200
