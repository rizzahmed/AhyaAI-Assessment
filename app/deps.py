from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.errors import AppError
from app.models import User
from app.security import decode_access_token

_bearer = HTTPBearer(auto_error=False)


async def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> User:
    if creds is None:
        raise AppError(401, "invalid_token", "Missing access token", headers={"WWW-Authenticate": "Bearer"})
    user = await session.get(User, decode_access_token(creds.credentials))
    if user is None:
        raise AppError(401, "invalid_token", "User not found", headers={"WWW-Authenticate": "Bearer"})
    return user
