from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import AppError
from app.models import RefreshToken, User
from app.redis_client import count_login_attempt, reset_login_attempts
from app.schemas import LoginIn, RefreshIn, RegisterIn, TokenPair, UserOut
from app.security import (
    create_access_token, hash_password, hash_token, new_refresh_token, verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])


async def issue_tokens(session: AsyncSession, user_id: int) -> TokenPair:
    settings = get_settings()
    token, token_hash = new_refresh_token()
    session.add(RefreshToken(
        user_id=user_id,
        token_hash=token_hash,
        expires_at=datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_days),
    ))
    await session.commit()
    return TokenPair(
        access_token=create_access_token(user_id),
        refresh_token=token,
        expires_in=settings.access_token_minutes * 60,
    )


@router.post("/register", status_code=201, response_model=UserOut)
async def register(body: RegisterIn, session: AsyncSession = Depends(get_session)):
    user = User(
        email=body.email,
        password_hash=await hash_password(body.password),
        base_currency=body.base_currency,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:  # the unique index on email decides, so two parallel sign-ups are safe
        raise AppError(409, "email_taken", "This email is already registered")
    return user


@router.post("/login", response_model=TokenPair)
async def login(body: LoginIn, session: AsyncSession = Depends(get_session)):
    allowed, retry_after = await count_login_attempt(body.email)
    if not allowed:
        raise AppError(429, "too_many_attempts", "Too many login attempts, try again later",
                       headers={"Retry-After": str(retry_after)})

    user = (await session.execute(select(User).where(User.email == body.email))).scalar_one_or_none()
    if user is None or not await verify_password(body.password, user.password_hash):
        raise AppError(401, "invalid_credentials", "Wrong email or password")

    await reset_login_attempts(body.email)
    return await issue_tokens(session, user.id)


@router.post("/refresh", response_model=TokenPair)
async def refresh(body: RefreshIn, session: AsyncSession = Depends(get_session)):
    token_hash = hash_token(body.refresh_token)

    # One statement revokes the old token and tells us who it belonged to. Because it only matches
    # tokens that are not revoked yet, two parallel requests with the same token cannot both win.
    row = (await session.execute(
        text("UPDATE refresh_tokens SET revoked_at = now() "
             "WHERE token_hash = :h AND revoked_at IS NULL AND expires_at > now() RETURNING user_id"),
        {"h": token_hash},
    )).first()

    if row is None:
        old = (await session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash))).scalar_one_or_none()
        if old is not None and old.revoked_at is not None:
            # An already-used token came back. Someone copied it, so kill every token of this user.
            await session.execute(
                update(RefreshToken)
                .where(RefreshToken.user_id == old.user_id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=datetime.now(timezone.utc)))
            await session.commit()
        raise AppError(401, "invalid_refresh_token", "Invalid or expired refresh token")

    return await issue_tokens(session, row.user_id)


@router.post("/logout", status_code=204)
async def logout(body: RefreshIn, session: AsyncSession = Depends(get_session)):
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.token_hash == hash_token(body.refresh_token), RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc)))
    await session.commit()
    return Response(status_code=204)
