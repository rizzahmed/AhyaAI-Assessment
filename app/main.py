from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import engine, get_session
from app.errors import install_error_handlers
from app.redis_client import close_redis
from app.routers import auth, categories, expenses, imports, notifications, receipts, reports

api = APIRouter(prefix="/api/v1")
api.include_router(auth.router)
api.include_router(categories.router)
api.include_router(imports.router)  # before expenses: /expenses/import must not be read as /expenses/{id}
api.include_router(expenses.router)
api.include_router(receipts.router)
api.include_router(reports.router)
api.include_router(notifications.router)


@api.get("/health")
async def health(session: AsyncSession = Depends(get_session)):
    await session.execute(text("SELECT 1"))
    return {"status": "ok"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await engine.dispose()
    await close_redis()


def create_app() -> FastAPI:
    app = FastAPI(title="Expense Tracker API", version="0.1.0", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(api)
    return app


app = create_app()
