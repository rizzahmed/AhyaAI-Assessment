import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import get_settings

log = logging.getLogger("app.redis")
_client: Redis | None = None


def get_redis() -> Redis:
    global _client
    if _client is None:
        _client = Redis.from_url(get_settings().redis_url, decode_responses=True)
    return _client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def count_login_attempt(email: str) -> tuple[bool, int]:
    """Counts one login attempt for this email. Returns (allowed, seconds_until_the_window_ends).

    The counter lives in Redis, so every API server shares it. The three commands run in one
    MULTI/EXEC block: SET ... NX only creates the key (with its 15 minute life) if it is missing,
    then INCR adds one. We count before checking the password, so parallel guesses cannot
    sneak past the limit. A successful login deletes the key.
    """
    s = get_settings()
    key = f"login_attempts:{email}"
    try:
        async with get_redis().pipeline(transaction=True) as pipe:
            pipe.set(key, 0, ex=s.login_window_seconds, nx=True)
            pipe.incr(key)
            pipe.ttl(key)
            _, count, ttl = await pipe.execute()
    except (RedisError, OSError):
        # Redis is down: let people log in (fail open). Passwords are still checked and argon2 is slow,
        # so this is a weaker defence, not an open door. See "If Redis is down" in the README.
        log.warning("redis unavailable, login rate limit skipped")
        return True, 1
    return count <= s.login_max_attempts, max(int(ttl), 1)


async def reset_login_attempts(email: str) -> None:
    try:
        await get_redis().delete(f"login_attempts:{email}")
    except (RedisError, OSError):
        log.warning("redis unavailable, could not reset the login counter")
