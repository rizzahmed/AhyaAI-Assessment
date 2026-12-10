"""Idempotency-Key for POST /expenses, using only PostgreSQL.

The key row is written in the SAME transaction as the expense:

    INSERT ... ON CONFLICT (user_id, key) DO UPDATE ... WHERE expires_at < now()

* Request A inserts the key (not committed yet). Request B (same key, same moment) runs the same INSERT and PostgreSQL
  makes B WAIT, because the unique index entry of A is not final yet.
* When A commits, B's INSERT finds a live key and returns nothing, so B reads A's saved response and sends it again.
  If A fails and rolls back, B simply gets the key and does the work itself.
* So only one request creates the expense, there is no "in progress" flag that could be stuck after a crash (the key
  and the expense are saved together or not at all), and no Redis lock is needed.
* The WHERE expires_at < now() lets a new request take over a key that is older than 24 hours, in the same statement.
  The worker deletes old rows from time to time.
"""
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError


def request_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class Replay:
    status: int
    body: dict[str, Any]


async def begin(session: AsyncSession, user_id: int, key: str, req_hash: str) -> Replay | None:
    """None: you own the key, do the work. Replay: this request was already done, send this response again."""
    claimed = await session.execute(
        text("""
            INSERT INTO idempotency_keys (user_id, key, request_hash, expires_at)
            VALUES (:user_id, :key, :hash, now() + make_interval(hours => :hours))
            ON CONFLICT (user_id, key) DO UPDATE
               SET request_hash = EXCLUDED.request_hash, response_status = NULL, response_body = NULL,
                   created_at = now(), expires_at = EXCLUDED.expires_at
             WHERE idempotency_keys.expires_at < now()
            RETURNING 1
        """),
        {"user_id": user_id, "key": key, "hash": req_hash, "hours": get_settings().idempotency_ttl_hours},
    )
    if claimed.first() is not None:
        return None

    saved = (await session.execute(
        text("SELECT request_hash, response_status, response_body FROM idempotency_keys "
             "WHERE user_id = :user_id AND key = :key"),
        {"user_id": user_id, "key": key},
    )).one()
    if saved.request_hash != req_hash:
        raise AppError(422, "idempotency_key_reuse", "This Idempotency-Key was already used with a different body")
    return Replay(saved.response_status, saved.response_body)


async def finish(session: AsyncSession, user_id: int, key: str, status: int, body: dict[str, Any]) -> None:
    await session.execute(
        text("UPDATE idempotency_keys SET response_status = :status, response_body = CAST(:body AS jsonb) "
             "WHERE user_id = :user_id AND key = :key"),
        {"status": status, "body": json.dumps(body), "user_id": user_id, "key": key},
    )
